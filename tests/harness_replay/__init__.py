"""Deterministic NDJSON wire-replay contract testing framework for Cognitrix harnesses.

Modeled on t3code's ``packages/provider-testing`` (``AdapterContractDriver``,
``AdapterHarness``, labeled replay gates), this package replays recorded NDJSON
wire transcripts against Cognitrix's real ``harness.stream()``, ``harness_rpc.Peer``,
``AcpTurn``, and ``CodexTurn`` drivers with zero live CLI binaries or network calls.
"""
from __future__ import annotations

from .runner import (
    FIXTURES_DIR,
    ContractHarness,
    InvariantViolationError,
    ReplayProcess,
    ReplayResult,
    StreamInvariantChecker,
    StubSteer,
    TranscriptStep,
    load_fixture,
    load_steps,
)

__all__ = [
    'FIXTURES_DIR',
    'ContractHarness',
    'InvariantViolationError',
    'ReplayProcess',
    'ReplayResult',
    'StreamInvariantChecker',
    'StubSteer',
    'TranscriptStep',
    'load_fixture',
    'load_steps',
]
