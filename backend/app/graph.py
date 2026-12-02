"""Stage 4 model calls as a LangGraph graph: the header pass and every line-item chunk run in parallel.

    START --plan--> Send(header) ┐
                    Send(items, chunk 1..n) ┼--> merge --> END

The passes are independent (each gets its own pages + layout text), so total time is the slowest
call instead of the sum. Real speed-up needs the model server to accept parallel requests
(llama-server -np N, vLLM, Anthropic); with one slot the calls just queue, same as sequential.
EXTRACT_PARALLEL caps concurrent model calls per invoice; EXTRACT_ORCHESTRATOR=sequential turns it off.
"""
import operator
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send


class State(TypedDict, total=False):
    pages: Any
    document: dict
    cfg: dict
    groups: list[list[int]]
    results: Annotated[list[tuple], operator.add]   # (kind, index, Result), filled by parallel nodes
    header: dict
    items: list[dict]
    calls: list


def _plan(state: State) -> dict:
    from .extraction import _chunks
    return {"groups": _chunks(state["document"])}


def _fan_out(state: State) -> list[Send]:
    common = {"pages": state["pages"], "document": state["document"], "cfg": state["cfg"]}
    sends = [Send("header", common)]
    n = len(state["groups"])
    sends += [Send("items", {**common, "group": g, "index": i, "total": n})
              for i, g in enumerate(state["groups"], 1)]
    return sends


def _header(state: dict) -> dict:
    from .extraction import header_pass
    return {"results": [("header", 0, header_pass(state["pages"], state["document"], state["cfg"]))]}


def _items(state: dict) -> dict:
    from .extraction import items_pass
    r = items_pass(state["pages"], state["document"], state["cfg"], state["group"], state["index"], state["total"])
    return {"results": [("items", state["index"], r)]}


def _merge(state: State) -> dict:
    from .extraction import merge_items
    res = sorted(state["results"], key=lambda x: (x[0] != "header", x[1]))
    header = res[0][2]
    chunks = [r for _, _, r in res[1:]]
    return {"header": header.data, "items": merge_items(chunks), "calls": [header] + chunks}


def _build():
    g = StateGraph(State)
    g.add_node("plan", _plan)
    g.add_node("header", _header)
    g.add_node("items", _items)
    g.add_node("merge", _merge)
    g.add_edge(START, "plan")
    g.add_conditional_edges("plan", _fan_out, ["header", "items"])
    g.add_edge(["header", "items"], "merge")
    g.add_edge("merge", END)
    return g.compile()


GRAPH = _build()


def extract(pages, document: dict, cfg: dict):
    parallel = max(1, int(cfg.get("extract_parallel") or 4))
    out = GRAPH.invoke({"pages": pages, "document": document, "cfg": cfg, "results": []},
                       config={"max_concurrency": parallel})
    return out["header"], out["items"], out["calls"]
