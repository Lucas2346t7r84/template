def count_people_mode(raw_text: str, mode: str = "all") -> tuple[int, str]:
    normalized_mode = (
        "no_extras"
        if mode.strip().lower() in ("no_extras", "no extras", "unique", "dedup")
        else "all"
    )
    # Matches @(...) entries so normal text/notes aren't counted
    entries = [
        m.strip()
        for m in re.findall(r"@\(([^()\n]+)\)", raw_text)
        if m.strip()
    ]

    if normalized_mode == "all":
        return len(entries), "all"

    seen = {re.sub(r"\s+", " ", item.lower()) for item in entries}
    return len(seen), "no_extras"
