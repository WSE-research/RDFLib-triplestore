"""Tests of the writable datasets that are kept on disk (persistent_dataset.py)."""
import importlib
import json
import os
import sys
import threading

import pytest
import rdflib
from fastapi.testclient import TestClient
from rdflib.plugins import sparql

import persistent_dataset

JSON = {"accept": "application/sparql-results+json"}
G = "<http://example.org/g>"
H = "<http://example.org/h>"


@pytest.fixture(autouse=True)
def rdflib_settings():
    """Mounting a persistent dataset changes settings of RDFLib: undo that after each test."""
    before = rdflib.NORMALIZE_LITERALS, sparql.SPARQL_LOAD_GRAPHS, sparql.SPARQL_DEFAULT_GRAPH_UNION
    evals = dict(sparql.CUSTOM_EVALS)
    yield
    rdflib.NORMALIZE_LITERALS, sparql.SPARQL_LOAD_GRAPHS, sparql.SPARQL_DEFAULT_GRAPH_UNION = before
    sparql.CUSTOM_EVALS.clear()
    sparql.CUSTOM_EVALS.update(evals)


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Start the service with the writable dataset 'notes'; calling it again is a restart."""
    sample = tmp_path / "data" / "sample"
    sample.mkdir(parents=True)
    (sample / "graph.ttl").write_text('<http://example.org/a> <http://example.org/b> "read-only" .', encoding="utf-8")
    (tmp_path / "persistent-data").mkdir()
    monkeypatch.chdir(tmp_path)

    def start(names="notes"):
        monkeypatch.setenv("PERSISTENT_DATASETS", names)
        sys.modules.pop("app", None)
        return TestClient(importlib.import_module("app").app)

    yield start
    sys.modules.pop("app", None)


def update(client, text, **options):
    return client.post("/notes/update", data={"update": text}, **options)


def rows(client, text, **parameters):
    response = client.post("/notes/query", data={"query": text, **parameters}, headers=JSON)
    assert response.status_code == 200, response.text
    return [{name: cell["value"] for name, cell in row.items()} for row in response.json()["results"]["bindings"]]


def everything(client):
    return sorted((r["s"], r["p"], r["o"], r["g"]) for r in rows(client, "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }"))


def files(tmp_path):
    return sorted(file.name for file in (tmp_path / "persistent-data" / "notes").iterdir())


def test_off_by_default(start):
    client = start(names="")
    assert list(client.get("/health/").json()) == ["sample"]
    assert client.get("/notes").status_code == 404
    assert rdflib.NORMALIZE_LITERALS is True


def test_an_update_survives_a_restart(start, tmp_path):
    client = start()
    response = update(client, f'INSERT DATA {{ GRAPH {G} {{ <urn:s> <urn:p> "1", "zwei"@de }} GRAPH {H} {{ <urn:s> <urn:p> 3 }} }}')
    assert response.status_code == 204
    before = everything(client)
    assert len(before) == 3
    assert len(files(tmp_path)) == 2                            # one file per named graph
    assert everything(start()) == before


def test_values_are_kept_exactly(start):
    values = ["01", "a\nb", 'quote " and \\ backslash', "\\u00f1 is not ñ", "\\\\server", "😀", " "]
    client = start()
    for number, value in enumerate(values):
        assert update(client, f"INSERT DATA {{ GRAPH {G} {{ <urn:{number}> <urn:p> {json.dumps(value, ensure_ascii=False)} }} }}").status_code == 204
    update(client, f'INSERT DATA {{ GRAPH {G} {{ <urn:7> <urn:p> "007"^^<http://www.w3.org/2001/XMLSchema#integer> }} }}')
    update(client, f'INSERT DATA {{ GRAPH {G} {{ <urn:8> <urn:p> "\\u00f1" }} }}')          # an escape for one character
    for running in (client, start()):
        found = rows(running, f"SELECT ?v WHERE {{ GRAPH {G} {{ ?s <urn:p> ?v }} }} ORDER BY ?s")
        assert [row["v"] for row in found] == values + ["007", "ñ"]


def test_a_blank_node_in_two_graphs_stays_one_node(start):
    client = start()
    update(client, f"INSERT DATA {{ GRAPH {G} {{ _:b <urn:p> 1 }} GRAPH {H} {{ _:b <urn:q> 2 }} }}")
    question = f"SELECT ?b WHERE {{ GRAPH {G} {{ ?b <urn:p> 1 }} GRAPH {H} {{ ?b <urn:q> 2 }} }}"
    assert len(rows(client, question)) == 1
    assert len(rows(start(), question)) == 1


def test_default_graph_and_emptied_graph(start, tmp_path):
    client = start()
    update(client, f"INSERT DATA {{ <urn:s> <urn:p> 1 . GRAPH {G} {{ <urn:s> <urn:p> 2 }} }}")
    client = start()
    assert rows(client, "SELECT ?o WHERE { ?s ?p ?o }") == [{"o": "1"}]
    assert update(client, f"DROP GRAPH {G}").status_code == 204
    assert len(files(tmp_path)) == 1
    update(client, f"INSERT DATA {{ GRAPH {H} {{ <urn:s> <urn:p> 3 }} }}")
    update(client, f"DELETE WHERE {{ GRAPH {H} {{ ?s ?p ?o }} }}")
    assert rows(client, "SELECT ?g WHERE { GRAPH ?g {} }") == []
    assert everything(start()) == []


@pytest.mark.parametrize("operation", ["CLEAR DEFAULT", "DROP DEFAULT", "DELETE WHERE { ?s ?p ?o }"])
def test_the_default_graph_is_not_the_whole_dataset(start, operation):
    client = start()
    update(client, f"INSERT DATA {{ <urn:s> <urn:p> 1 . GRAPH {G} {{ <urn:s> <urn:p> 2 }} }}")
    assert update(client, operation).status_code == 204
    assert rows(client, "SELECT ?o WHERE { ?s ?p ?o }") == []
    assert [row[2] for row in everything(client)] == ["2"] == [row[2] for row in everything(start())]


@pytest.mark.parametrize("text", [
    "INSERT DATA { broken",
    "LOAD <http://example.org/data.ttl>",
    f"INSERT DATA {{ GRAPH {G} {{ <urn:new> <urn:p> 1 }} }} ; LOAD <http://example.org/data.ttl>",
])
def test_a_refused_update_changes_nothing(start, text):
    client = start()
    update(client, f"INSERT DATA {{ GRAPH {G} {{ <urn:s> <urn:p> 1 }} }}")
    before = everything(client)
    assert update(client, text).status_code == 400
    assert everything(client) == before == everything(start())
    assert client.post("/notes/update", data={}).status_code == 400


def test_a_full_disk_changes_nothing(start, tmp_path, monkeypatch):
    client = start()
    update(client, f"INSERT DATA {{ GRAPH {G} {{ <urn:s> <urn:p> 1 }} }}")
    before, on_disk = everything(client), files(tmp_path)

    def full(_):
        raise OSError("No space left on device")

    with monkeypatch.context() as broken:
        broken.setattr(persistent_dataset.os, "fsync", full)
        response = update(client, f"DELETE DATA {{ GRAPH {G} {{ <urn:s> <urn:p> 1 }} }} ; INSERT DATA {{ GRAPH {H} {{ <urn:s> <urn:p> 2 }} }}")
    assert response.status_code == 500
    assert "No space left" not in response.text                 # internal, for the log only
    assert everything(client) == before
    assert files(tmp_path) == on_disk
    assert everything(start()) == before


def test_from_and_protocol_parameters_select_graphs(start):
    client = start()
    update(client, f"INSERT DATA {{ <urn:s> <urn:p> 0 . GRAPH {G} {{ <urn:s> <urn:p> 1 }} GRAPH {H} {{ <urn:s> <urn:p> 2 }} }}")
    assert rows(client, f"SELECT ?o FROM {G} WHERE {{ ?s ?p ?o }}") == [{"o": "1"}]
    assert rows(client, f"SELECT ?o FROM NAMED {H} WHERE {{ GRAPH ?g {{ ?s ?p ?o }} }}") == [{"o": "2"}]
    parameter = {"default-graph-uri": G.strip("<>")}
    assert rows(client, "SELECT ?o WHERE { ?s ?p ?o }", **parameter) == [{"o": "1"}]
    parameter = {"named-graph-uri": H.strip("<>")}
    assert rows(client, "SELECT ?o WHERE { GRAPH ?g { ?s ?p ?o } }", **parameter) == [{"o": "2"}]


def test_ways_to_ask(start):
    client = start()
    direct = client.post("/notes/update", content=f'INSERT DATA {{ GRAPH {G} {{ <urn:s> <urn:p> "ö" }} }}'.encode(),
                         headers={"content-type": "application/sparql-update"})
    assert direct.status_code == 204
    select = f"SELECT ?o WHERE {{ GRAPH {G} {{ ?s ?p ?o }} }}"
    assert client.get("/notes", params={"query": select}, headers=JSON).json()["results"]["bindings"][0]["o"]["value"] == "ö"
    body = client.post("/notes/query", content=select, headers={"content-type": "application/sparql-query", "accept": "text/csv"})
    assert body.headers["content-type"].startswith("text/csv")
    assert body.text.split() == ["o", "ö"]
    turtle = client.get("/notes", params={"query": f"CONSTRUCT {{ ?s ?p ?o }} WHERE {{ GRAPH {G} {{ ?s ?p ?o }} }}"})
    assert turtle.headers["content-type"].startswith("text/turtle")
    assert len(rdflib.Graph().parse(data=turtle.text, format="turtle")) == 1
    assert client.post("/notes/query", data={"query": "ASK {}"}, headers=JSON).json()["boolean"] is True
    assert client.get("/notes", params={"query": "SELECT broken"}).status_code == 400
    page = client.get("/notes").text
    assert "yasgui" in page.lower() and persistent_dataset.EXAMPLE in page


def test_group_by_over_nothing_has_no_rows(start):
    client = start()
    assert rows(client, "SELECT ?s (COUNT(*) AS ?n) WHERE { ?s ?p ?o } GROUP BY ?s") == []
    assert rows(client, "SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o }") == [{"n": "0"}]


def test_pages_of_other_websites_are_refused(start):
    client = start()
    text = f"INSERT DATA {{ GRAPH {G} {{ <urn:s> <urn:p> 1 }} }}"
    assert update(client, text, headers={"origin": "https://elsewhere.example"}).status_code == 403
    assert client.get("/notes", headers={"origin": "null"}).status_code == 403
    assert everything(client) == []
    assert update(client, text, headers={"origin": "http://testserver"}).status_code == 204
    assert update(client, text, headers={"origin": "http://127.0.0.1:20000"}).status_code == 204        # EXTERNAL_SERVER
    read_only = client.get("/sample", params={"query": "ASK {}"}, headers={"origin": "https://elsewhere.example"})
    assert read_only.status_code == 200                         # the published data stay open to everyone


def test_health_shows_the_dataset(start):
    client = start()
    update(client, f"INSERT DATA {{ <urn:s> <urn:p> 0 . GRAPH {G} {{ <urn:s> <urn:p> 1 }} }}")
    health = client.get("/health/").json()
    assert set(health) == {"sample", "notes"}
    assert health["notes"]["data"] == {"status": "OK", "number_of_triples": 2}


@pytest.mark.parametrize("names", ["sample", "health", "docs", "a/b", "../x"])
def test_names_that_are_refused(start, names):
    with pytest.raises(SystemExit, match="cannot be the name"):
        start(names)


def test_a_missing_folder_stops_the_service(start, tmp_path):
    (tmp_path / "persistent-data").rmdir()
    with pytest.raises(SystemExit, match="does not exist"):
        start()


def test_two_datasets_are_separate(start):
    client = start("notes, others")
    update(client, f"INSERT DATA {{ GRAPH {G} {{ <urn:s> <urn:p> 1 }} }}")
    other = client.get("/others", params={"query": "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } }"}, headers=JSON)
    assert other.json()["results"]["bindings"] == []


def test_queries_while_updates_run(tmp_path):
    dataset = persistent_dataset.PersistentDataset(tmp_path / "busy")
    dataset.update(f"INSERT DATA {{ GRAPH {G} {{ {' '.join(f'<urn:{n}> <urn:p> {n} .' for n in range(300))} }} }}")
    problems, done = [], threading.Event()

    def ask():
        while not done.is_set():
            try:
                found = len(dataset.query(f"SELECT * WHERE {{ GRAPH {G} {{ ?s <urn:p> ?o }} }}"))
                assert found >= 300
            except Exception as problem:
                problems.append(repr(problem))

    asking = [threading.Thread(target=ask) for _ in range(3)]
    for thread in asking:
        thread.start()
    for n in range(40):
        dataset.update(f"INSERT DATA {{ GRAPH {G} {{ <urn:more{n}> <urn:p> {n} }} GRAPH <urn:g{n}> {{ <urn:s> <urn:p> {n} }} }}")
    done.set()
    for thread in asking:
        thread.join()
    assert problems == []
    assert len(os.listdir(tmp_path / "busy")) == 41
