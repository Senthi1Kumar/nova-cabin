"""Dollar costs per provider call and the per-job ledger."""

TAVILY_CREDIT = 0.008
EXA_SEARCH = 0.005
EXA_CONTENTS_PAGE = 0.001
EXA_AGENT_LOW = 0.025
TAVILY_RESEARCH_DEFAULT = 0.10
TAVILY_RESEARCH_CREDITS = 15.0
EXA_SEARCH_CREDITS = 1.0
EXA_CONTENTS_PAGE_CREDITS = 0.2
EXA_AGENT_CREDITS = 5.0


class CostLedger:
    def __init__(self, cap_usd: float, credits_cap: float = 40.0, billing: str = "paid"):
        self.cap = float(cap_usd)
        self.spent = 0.0
        self.items: list[tuple[str, float]] = []
        self.credits_cap = float(credits_cap)
        self.credits = 0.0
        self.billing = "free" if str(billing).strip().lower() == "free" else "paid"

    def add_credits(self, n: float, what: str) -> None:
        self.credits += float(n)

    def charge(self, usd: float, credits: float, what: str) -> None:
        """Search spend: dollars on a paid plan, plan credits on a free one."""
        if self.billing == "free":
            self.add_credits(credits, what)
        else:
            self.add(usd, what)

    def credits_over(self) -> bool:
        return self.credits >= self.credits_cap

    def search_over(self) -> bool:
        return self.credits_over() if self.billing == "free" else self.over()

    def can_afford(self, usd: float, credits: float) -> bool:
        if self.billing == "free":
            return self.credits_cap - self.credits >= credits
        return self.left >= usd

    def add(self, usd: float, what: str) -> None:
        self.spent += float(usd)
        self.items.append((what, float(usd)))

    @property
    def left(self) -> float:
        return max(0.0, self.cap - self.spent)

    def over(self) -> bool:
        return self.spent >= self.cap


def tavily_search_credits(advanced: bool) -> int:
    return 2 if advanced else 1


def tavily_extract_credits(n_urls: int) -> int:
    return max(1, -(-n_urls // 5))


def tavily_map_credits(n_pages: int) -> int:
    return max(1, -(-n_pages // 10))


def tavily_search_cost(advanced: bool) -> float:
    return TAVILY_CREDIT * tavily_search_credits(advanced)


def tavily_extract_cost(n_urls: int) -> float:
    return TAVILY_CREDIT * tavily_extract_credits(n_urls)


def tavily_map_cost(n_pages: int) -> float:
    return TAVILY_CREDIT * tavily_map_credits(n_pages)
