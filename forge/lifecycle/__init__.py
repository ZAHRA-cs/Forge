"""Deployment admission and read interfaces.

Execution and observations live separately in forge.lifecycle.execution. Future
public adapters receive only DeploymentLifecycleService, never that interface.
"""
from forge.lifecycle.service import DeploymentLifecycleService
from forge.lifecycle.types import DeploymentRequest

__all__ = ["DeploymentLifecycleService", "DeploymentRequest"]
