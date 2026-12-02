"""Display metadata for a hook refusal that can only be replaced by a human review."""


class NativeApprovalHeader(str):
    refusal: str
    fields: tuple[str, ...]
    note: str

    @classmethod
    def from_refusal(cls, refusal: str, fields: tuple[str, ...], note: str):
        header = cls(note or "Approval header required")
        header.refusal = refusal
        header.fields = fields
        header.note = note
        return header

    def binding(self):
        return self.refusal, self.fields, self.note

    def render(self, source: str, *, code: bool) -> str:
        from agent.redact import redact_approval_display

        what, why, risk, undo = self.fields
        action = "Run Python" if code else "Run a shell command"
        what = what or self.note
        if not what.strip() and len(source) <= 16_384:
            safe_source = redact_approval_display(source, force=True)
            first = ""
            for line in safe_source.splitlines():
                line = line.strip()
                if not line or line.startswith(("#", "⟨+")):
                    continue
                first = first or line
                if not code or not line.startswith(("import ", "from ")):
                    first = line
                    break
            if first:
                what = f"{action}: {first}"
        defaults = (
            action,
            "Purpose not provided. Review the full action below.",
            "This script may change files or start other programs.",
            "No undo was provided; effects may be irreversible.",
        )
        values = (what, why, risk, undo)
        lines = []
        for label, value, default in zip(("KEVIN", "WHY", "RISK", "UNDO"), values, defaults):
            safe = redact_approval_display(value, force=True)
            words = "".join(c if c.isprintable() else " " for c in safe).split()
            text = " ".join(words[:15] if label == "KEVIN" else words)[:110] or default
            lines.append(f"{label}: {text}")
        return "\n".join(lines)

    def require_review(self, decision: dict) -> dict:
        if decision.get("approved") and decision.get("_reviewed_header") != self.binding():
            return self.unreviewed()
        if decision.get("status") == "pending_approval":
            return self.unreviewed()
        return decision

    def unreviewed(self) -> dict:
        return {"approved": False, "status": "blocked", "message": self.refusal}
