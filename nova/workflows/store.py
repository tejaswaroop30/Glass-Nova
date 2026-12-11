"""nova.workflows.store - DPAPI-protected JSON workflow storage with directory confinement."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from .core import Workflow, WorkflowStep


class WorkflowStore:
    """JSON store restricted to a caller-selected workflows directory."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory).expanduser().resolve()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            import tempfile
            fallback = Path(tempfile.gettempdir()) / "PC_Complete_Assistant" / "workflows"
            fallback.mkdir(parents=True, exist_ok=True)
            self.directory = fallback.resolve()

    def save(self, workflow: Workflow) -> Path:
        raw_id = str(workflow.workflow_id or "").strip()
        clean_id = Path(raw_id).name
        if not raw_id or raw_id != clean_id or clean_id in (".", "..") or any(sep in raw_id for sep in ("/", "\\")):
            raise ValueError("Invalid workflow_id.")
        path = (self.directory / f"{clean_id}.json").resolve()
        if path.parent != self.directory:
            raise ValueError("Workflow must be saved inside Nova's workflows directory.")
        payload = {
            "version": getattr(workflow, "version", 1),
            "workflow_id": workflow.workflow_id,
            "name": workflow.name,
            "created_at": workflow.created_at,
            "steps": [asdict(step) for step in workflow.steps],
        }
        from nova_dpapi import dump_protected_json
        dump_protected_json(path, payload, indent=2)
        return path

    def load(self, path: str | Path) -> Workflow:
        target = Path(path).expanduser().resolve()
        if target.parent != self.directory:
            raise ValueError("Workflow must be loaded from Nova's workflows directory.")
        from nova_dpapi import load_protected_json
        data = load_protected_json(target)
        steps = [WorkflowStep.from_dict(item) for item in data.get("steps", []) if isinstance(item, dict)]
        return Workflow(
            data["workflow_id"],
            data["name"],
            data["created_at"],
            steps,
            version=int(data.get("version", 1)),
        )

    def list_workflows(self) -> list[Workflow]:
        out: list[Workflow] = []
        for p in sorted(self.directory.glob("*.json")):
            try:
                out.append(self.load(p))
            except Exception:
                continue
        out.sort(key=lambda w: w.created_at, reverse=True)
        return out

    def delete(self, workflow_id: str) -> bool:
        clean_id = Path(str(workflow_id)).name
        if clean_id.endswith(".json"):
            target = (self.directory / clean_id).resolve()
        else:
            target = (self.directory / f"{clean_id}.json").resolve()
        if target.parent != self.directory or not target.exists():
            return False
        target.unlink()
        return True


__all__ = ["WorkflowStore"]
