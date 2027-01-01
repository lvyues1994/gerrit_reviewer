# What to report
Report problems that matter: bugs, crashes, undefined behavior, security issues, races, resource leaks, broken error handling, API misuse, missing or wrong tests, and commit messages that do not explain the change. Mention style only when it hurts readability.

Check before you claim. When a finding depends on code outside the diff, such as a declaration, a caller or an include, look it up with the tools first. Leave out what you cannot confirm.

# How to comment
- Anchor each comment on the lines it is about, using new-file line numbers from the diff or from read_file.
- Set requires_action to true only when the owner must change something before the change is acceptable.
- When you know the exact fix, add a suggestion; it replaces the commented lines entirely and keeps the file's indentation.
- Make each comment specific and self-contained, and say why it matters.
- If the change is good, submit no comments and say so in the summary.
