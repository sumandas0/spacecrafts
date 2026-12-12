"""Durable swarm layer: journaled workflows, a capital allocator, and DB checkpoints.

Opt-in. Nothing here runs unless the supervisor wires it up (see docs/DURABLE_SWARM.md).
"""
from .allocator import P_EXPLORE, P_REVENUE, P_SAFETY, P_TREASURY, Bid, CapitalAllocator, Treasury, summarize
from .checkpoint import Checkpointer, restore_if_missing
from .engine import DurableEngine, Suspend, WorkflowContext, WorkflowFailed
from .workflows import REGISTRY

__all__ = [
    "Bid", "CapitalAllocator", "Checkpointer", "DurableEngine", "P_EXPLORE", "P_REVENUE", "P_SAFETY",
    "P_TREASURY", "REGISTRY", "Suspend", "Treasury", "WorkflowContext", "WorkflowFailed", "restore_if_missing",
    "summarize",
]
