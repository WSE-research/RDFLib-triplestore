"""Writable datasets that are kept on disk.

The datasets in data/ are read-only and live in main memory. A persistent dataset can be
changed with SPARQL updates, and it is still there after a restart:

    /NAME           the query page in the browser; for programs the same as /NAME/query
    /NAME/query     SPARQL 1.1 Protocol, queries
    /NAME/update    SPARQL 1.1 Protocol, updates

RDFLib evaluates everything in main memory. On disk there is one N-Quads file per named graph,
in the folder of the dataset. An update is confirmed only after every graph it changed has been
written, and all files are read again at the start. One running service per folder: a second one
would not see the changes of the first.
"""
import hashlib
import logging
import os
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import rdflib
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from rdflib import Dataset, URIRef
from rdflib.graph import DATASET_DEFAULT_GRAPH_ID
from rdflib.plugins import sparql
from rdflib.plugins.sparql.evaluate import evalAggregateJoin
from rdflib.plugins.stores.memory import Memory, SimpleMemory
from rdflib_endpoint import SparqlRouter
from starlette.routing import Match

NAME = re.compile(r"[A-Za-z0-9_-]+")
DESCRIPTION = "Writable dataset, kept on disk"
EXAMPLE = "SELECT * WHERE { GRAPH ?g { ?s ?p ?o } } LIMIT 100"
TABLES = {
    "application/sparql-results+json": "json",
    "application/sparql-results+xml": "xml",
    "text/csv": "csv",
}
GRAPHS = {"text/turtle": "turtle", "application/n-triples": "nt"}


class GraphByGraph(Memory):
    """RDFLib's store in main memory, with a separate index for every named graph.

    RDFLib's own store has one index for all graphs, so a question about one small graph gets
    slower with every other graph. This store also notes which graphs an update changes.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.graphs, self.indexes, self.changed = {}, {}, set()

    def add_graph(self, graph):
        self.graphs.setdefault(graph.identifier, graph)
        self.indexes.setdefault(graph.identifier, SimpleMemory())

    def remove_graph(self, graph):
        self.remove((None, None, None), graph)
        self.graphs.pop(graph.identifier, None)
        self.indexes.pop(graph.identifier, None)

    def add(self, triple, context, quoted=False):
        self.add_graph(context)
        self.changed.add(context.identifier)
        self.indexes[context.identifier].add(triple, context)

    def remove(self, triple_pattern, context=None):
        for name in self._names(context):
            self.changed.add(name)
            self.indexes[name].remove(triple_pattern)

    def triples(self, triple_pattern, context=None):
        for name in self._names(context):
            graph, index = self.graphs.get(name), self.indexes.get(name)
            if index is not None:
                for triple in self._found(index, triple_pattern):
                    yield triple, iter([graph])

    def contexts(self, triple=None):
        return iter([
            graph for name, graph in list(self.graphs.items())
            if triple is None or (name in self.indexes and self._found(self.indexes[name], triple))
        ])

    def __len__(self, context=None):
        return sum(len(index) for name, index in list(self.indexes.items())
                   if context is None or name == context.identifier)

    @staticmethod
    def _found(index, triple_pattern):
        """A copy of the matches; once more from the start if an update came in between."""
        while True:
            try:
                return [triple for triple, _ in index.triples(triple_pattern)]
            except (RuntimeError, KeyError):
                continue

    def _names(self, context):
        """The graphs a request is about: all of them, or the given one if it exists."""
        if context is None:
            return list(self.indexes)
        return [context.identifier] if context.identifier in self.indexes else []


class SameBlankNodes(dict):
    """Lets RDFLib's parser keep the identifiers of blank nodes, so that a node that is used in
    two graphs, and therefore stored in two files, is still the same node after a restart."""

    def get(self, key, default=None):
        return key


class PersistentDataset:
    """One dataset in main memory and its files on disk."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.folder.mkdir(exist_ok=True)
        self.store = GraphByGraph()
        self.graph = Dataset(store=self.store)
        self.one_update_at_a_time = threading.Lock()
        for file in sorted(self.folder.glob("*.nq")):
            self._read(file)
        logging.info(f"{len(self)} statements read from {self.folder}")

    def __len__(self):
        return len(self.store)

    def query(self, text, default_graphs=(), named_graphs=()):
        """Evaluate one query on everything, or on the graphs that the request or a FROM names."""
        query = sparql.prepareQuery(_spelled_out(text))
        clauses, query.algebra["datasetClause"] = query.algebra.datasetClause or [], None
        if not default_graphs and not named_graphs:
            default_graphs = [clause.default for clause in clauses if clause.default]
            named_graphs = [clause.named for clause in clauses if clause.named]
        if not default_graphs and not named_graphs:
            return self.graph.query(query)
        part = Dataset()
        for name in default_graphs:
            for triple in self.graph.get_context(URIRef(name)):
                part.default_graph.add(triple)
        for name in named_graphs:
            for triple in self.graph.get_context(URIRef(name)):
                part.graph(URIRef(name)).add(triple)
        return part.query(query)

    def update(self, text):
        """Run one update. If it fails, the dataset is put back to what the disk says."""
        update = sparql.prepareUpdate(_spelled_out(text))
        if any(operation.name == "Load" for operation in update.algebra):
            raise ValueError("LOAD is not supported, use INSERT DATA")
        with self.one_update_at_a_time:
            self.store.changed.clear()
            try:
                self.graph.update(update)
                self._save(set(self.store.changed))
                for name in set(self.store.changed):
                    if name != DATASET_DEFAULT_GRAPH_ID and not len(self.graph.get_context(name)):
                        self.graph.remove_graph(name)           # a graph without statements does not exist
            except Exception:
                for name in set(self.store.changed):
                    self.graph.get_context(name).remove((None, None, None))
                    if self._file(name).exists():
                        self._read(self._file(name))
                raise

    def _file(self, graph_name):
        return self.folder / f"{hashlib.sha256(str(graph_name).encode()).hexdigest()}.nq"

    def _read(self, file):
        """Add the graph in this file. RDFLib 7.6 empties the default graph of a dataset whenever it parses
        N-Quads into it: therefore parse into a new one and copy."""
        new = Dataset()
        new.parse(data=file.read_text(encoding="utf-8"), format="nquads", bnode_context=SameBlankNodes())
        for subject, predicate, value, name in new.quads():
            self.graph.get_context(name or DATASET_DEFAULT_GRAPH_ID).add((subject, predicate, value))

    def _save(self, graph_names):
        """First write all new files, then swap them in: a full disk or a crash never leaves half a file."""
        written = []
        try:
            for name in graph_names:
                in_graph = "" if name == DATASET_DEFAULT_GRAPH_ID else f"{name.n3()} "
                triples = self.graph.get_context(name).serialize(format="nt").split("\n")
                new = self._file(name).with_suffix(".new")
                written.append(new)
                with open(new, "w", encoding="utf-8", newline="\n") as file:
                    file.writelines(f"{triple[:-1]}{in_graph}.\n" for triple in sorted(triples) if triple)
                    file.flush()
                    os.fsync(file.fileno())
            for new in written:
                if new.stat().st_size:
                    os.replace(new, new.with_suffix(".nq"))
                else:                                           # nothing left in this graph
                    new.with_suffix(".nq").unlink(missing_ok=True)
                    new.unlink()
            self._sync_folder()
        finally:
            for new in written:
                new.unlink(missing_ok=True)

    def _sync_folder(self):
        """Make the swaps themselves durable; only POSIX systems can open a folder for that."""
        if os.name == "posix":
            folder = os.open(self.folder, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)


def _spelled_out(text):
    """RDFLib 7.6 takes an escaped backslash followed by u00f1 for the character ñ and then fails:
    write such a backslash as a code point."""
    return re.sub(r"\\\\([uU]?)", lambda found: r"\u005C\u005C" + found[1] if found[1] else found[0], text)


def _no_row_without_group(ctx, part):
    """GROUP BY over nothing has no rows (SPARQL 1.1); RDFLib 7.6 answers with an empty one."""
    if part.name != "AggregateJoin" or part.p.expr is None:
        raise NotImplementedError                               # not this case: RDFLib goes on as usual
    return (row for row in evalAggregateJoin(ctx, part) if len(row))


async def _parameters(request: Request, operation: str) -> dict:
    """The parameters of a request: from the URL, from a form, or the body is the operation itself."""
    values, body = parse_qs(request.url.query), (await request.body()).decode("utf-8")
    if f"application/sparql-{operation}" in request.headers.get("content-type", ""):
        return {**values, operation: [body]}
    return {**values, **parse_qs(body)}


def _failed(operation, problem):
    """The author of a query needs to know what is wrong with it. What is wrong with the disk goes to the log only."""
    if isinstance(problem, OSError):
        return JSONResponse({"message": f"{operation} failed: see the log of the service"}, status_code=500)
    return JSONResponse({"message": f"{operation} failed: {problem or type(problem).__name__}"}, status_code=400)


def _in_use(app, path):
    scope = {"type": "http", "method": "GET", "path": path, "root_path": "", "headers": []}
    return any(route.matches(scope)[0] is not Match.NONE for route in app.routes)


def mount(app: FastAPI, name: str, folder, external_url: str) -> PersistentDataset:
    """Add the persistent dataset `name`, stored in `folder`, to the service."""
    if not NAME.fullmatch(name) or _in_use(app, f"/{name}") or _in_use(app, f"/{name}/"):
        raise SystemExit(f"'{name}' cannot be the name of a persistent dataset: it is in use or has other "
                         "characters than letters, digits, '_' and '-'")
    if not Path(folder).parent.is_dir():
        raise SystemExit(f"The folder {Path(folder).parent} for persistent datasets does not exist. Create it, "
                         "or mount a volume there: without one, the data would disappear with the container.")
    rdflib.NORMALIZE_LITERALS = False                           # keep every value exactly as it was written
    sparql.SPARQL_LOAD_GRAPHS = False                           # FROM <x> means our graph x, never a download
    sparql.SPARQL_DEFAULT_GRAPH_UNION = False                   # otherwise CLEAR DEFAULT empties the named graphs, too
    sparql.CUSTOM_EVALS["no_row_without_group"] = _no_row_without_group
    dataset = PersistentDataset(folder)
    page = SparqlRouter(graph=Dataset(), title=name, description=DESCRIPTION, public_url=external_url,
                        example_queries={"All named graphs": {"query": EXAMPLE}})   # only its query page is used

    def answer(values, accepted):
        try:
            result = dataset.query(values["query"][0], values.get("default-graph-uri", ()),
                                   values.get("named-graph-uri", ()))
            formats = GRAPHS if result.type in ("CONSTRUCT", "DESCRIBE") else TABLES
            media_type = next((media for media in formats if media in accepted), next(iter(formats)))
            return Response(result.serialize(format=formats[media_type]), media_type=media_type)
        except Exception as problem:
            return _failed("query", problem)

    def change(values):
        try:
            dataset.update(values["update"][0])
            return Response(status_code=204)
        except Exception as problem:
            logging.exception(f"update of {name} failed")
            return _failed("update", problem)

    @app.middleware("http")
    async def own_pages_only(request: Request, call_next):
        """There is no login: the pages of other websites must not read or change the data from a browser."""
        origin, path = request.headers.get("origin"), request.url.path
        own = {request.headers.get("host"), urlsplit(external_url).netloc}
        if (path == f"/{name}" or path.startswith(f"/{name}/")) and origin and urlsplit(origin).netloc not in own:
            return JSONResponse({"message": f"requests from {origin} are not accepted"}, status_code=403)
        return await call_next(request)

    @app.api_route(f"/{name}", methods=["GET", "POST"])
    @app.api_route(f"/{name}/query", methods=["GET", "POST"])
    async def answer_query(request: Request):
        values = await _parameters(request, "query")
        if request.method == "GET" and "query" not in values:
            return page.serve_yasgui()
        return await run_in_threadpool(answer, values, request.headers.get("accept", ""))

    @app.post(f"/{name}/update")
    async def answer_update(request: Request):
        return await run_in_threadpool(change, await _parameters(request, "update"))

    return dataset
