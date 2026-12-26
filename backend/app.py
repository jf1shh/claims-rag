"""Documented ASGI entry point; uses the same factory as integration tests."""
from app_factory import create_app
from backend.api import ChatRequest, DeleteRequest, SearchRequest

__all__ = ["ChatRequest", "DeleteRequest", "SearchRequest", "app", "runtime"]

app = create_app()
runtime = app.state.runtime
