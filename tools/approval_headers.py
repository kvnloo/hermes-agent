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

    def render(self, *, code: bool) -> str:
        from agent.redact import redact_approval_display

        defaults = (
            "Run this Python code" if code else "Run this shell command",
            "Carry out the current request.",
            "This may change files or start other programs.",
            "There is no automatic undo. Review the action before approving.",
        )
        what, why, risk, undo = self.fields
        values = (what or self.note, why, risk, undo)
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
