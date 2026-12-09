"""Mock search_knowledge_base: keyword scoring over data/kb.json."""
import json
import re
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from app.tools.registry import ToolContext, ToolSpec

DATA_FILE = Path(__file__).parent / "data" / "kb.json"
_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "is", "of", "to", "and", "or", "for", "in", "on", "what", "how", "why", "with", "check"}


class SearchKnowledgeBaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=300, description="Free-text search query")


class Article(BaseModel):
    id: str
    title: str
    snippet: str
    score: float = Field(ge=0)


class SearchKnowledgeBaseOutput(BaseModel):
    results: list[Article] = Field(max_length=5)


@lru_cache
def _articles() -> list[dict]:
    return json.loads(DATA_FILE.read_text())


def _tokens(text: str) -> set[str]:
    return {t for t in _WORD.findall(text.lower()) if t not in _STOP}


def search(args: SearchKnowledgeBaseInput, ctx: ToolContext) -> SearchKnowledgeBaseOutput:
    query = _tokens(args.query)
    scored = []
    for art in _articles():
        title, body = _tokens(art["title"]), _tokens(art["body"] + " " + " ".join(art.get("tags", [])))
        score = 2 * len(query & title) + len(query & body)
        if score:
            scored.append(Article(id=art["id"], title=art["title"], snippet=art["body"][:280], score=score))
    scored.sort(key=lambda a: a.score, reverse=True)
    return SearchKnowledgeBaseOutput(results=scored[:3])


SEARCH_KNOWLEDGE_BASE = ToolSpec(
    name="search_knowledge_base",
    description="Search internal operations documentation (runbooks, policies). Returns up to 3 articles.",
    input_model=SearchKnowledgeBaseInput,
    output_model=SearchKnowledgeBaseOutput,
    handler=search,
)
