"""Errors shared by the orchestrator and the datastore adapters it drives.

OrchestratorError lives here, not in engine/orchestrator.py, so an adapter in
engine/datastores/ can raise it without importing the orchestrator (which
imports the adapter registry). engine.orchestrator re-exports it, so
``from engine.orchestrator import OrchestratorError`` names the same class.
"""

from __future__ import annotations


class OrchestratorError(Exception):
    """Raised when the orchestrator fails to stand up or tear down a run."""
