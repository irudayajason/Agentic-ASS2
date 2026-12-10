def render(result):
    def citations(ids):
        labels = []
        for key in dict.fromkeys(ids):
            passage = result["evidence"].get(key)
            if passage:
                labels.append(f'{passage["source"]}, {passage["location"]}')
            else:
                labels.append(f"unresolved citation {key}")
        return " [" + "; ".join(dict.fromkeys(labels)) + "]"

    lines = [f'# {result["topic"]}', "", "## Study notes", ""]
    lines.extend(f'- {note["text"]}{citations(note["citations"])}' for note in result["notes"])
    lines.extend(["", "## Quiz", ""])
    lines.extend(f'{i}. {q["prompt"]}' for i, q in enumerate(result["questions"], 1))
    lines.extend(["", "## Answer key", ""])
    lines.extend(f'{i}. {q["answer"]}{citations(q["citations"])}'
                 for i, q in enumerate(result["questions"], 1))
    return "\n".join(lines).rstrip() + "\n"
