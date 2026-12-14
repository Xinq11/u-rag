"""U-RAG asynchronous SDK. Heavy model and web frameworks live in separate packages."""

from typing import TYPE_CHECKING

from .types import Error, Identity, Knowledge, Options, Query, Text

if TYPE_CHECKING:
    from .client import RAG

__all__ = ["RAG", "Error", "Identity", "Knowledge", "Options", "Query", "Text"]


def __getattr__(name: str):
    # Keep the parser subprocess free of database and HTTP client imports.
    if name == "RAG":
        from .client import RAG

        return RAG
    raise AttributeError(name)
