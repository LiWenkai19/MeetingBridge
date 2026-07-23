"""MeetingBridge storage package.

Public APIs live in concrete submodules (`schema`, `sqlite_repo`, `chroma_repo`, `saga`,
`reconcile`) to keep import-time dependencies explicit and avoid eagerly loading ChromaDB.
"""

__version__ = "0.1.0"
