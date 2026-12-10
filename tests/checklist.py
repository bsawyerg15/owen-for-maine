"""Groups of named checks inside one pytest test.

Some tests check many things against one setup that builds up step by step (fetch, then save, then read), so they
record each check by name instead of stopping at the first failed assert. The test then fails if any check did, and
the message lists every failed check with its detail."""


class Checklist:
    def __init__(self):
        self.results = []  # (name, passed, detail)

    def __call__(self, name, passed, detail=""):
        self.results.append((name, bool(passed), detail))

    def start(self):
        self.results.clear()

    def assert_all_passed(self):
        failed = [(name, detail) for name, passed, detail in self.results if not passed]
        assert self.results, "no checks ran"
        assert not failed, f"{len(failed)}/{len(self.results)} checks failed:\n" + "\n".join(
            f"  ✗ {name}" + (f"\n      {str(detail)[:400]}" if detail else "") for name, detail in failed)
