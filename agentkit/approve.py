"""Console approver for "ask" decisions. Default answer is No; only an explicit "y" approves.

It is only ever called when the profile is interactive. EOF (no console, e.g. piped stdin) means no.
"""


def console_approver(summary: str) -> bool:
    try:
        answer = input(f"\n[approval needed] {summary}\nAllow this one call? [y/N]: ")
    except EOFError:
        return False
    return answer.strip().lower() == "y"
