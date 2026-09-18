# Repository workflow

The user has requested that completed project changes also be recorded in GitHub.

- This directory is the application repository; parent reference projects, tool
  installations, runtime data, and downloaded archives are not application source.
- Use the existing repository-local Git identity. The requested commit email is
  `raoofmoayedi@gmail.com`.
- Preserve other people's changes. Inspect the diff and run checks appropriate to
  the change before committing a coherent, completed task.
- After committing completed authorized work, push to the configured upstream
  branch. This is the user's standing instruction; do not ask again for ordinary
  commits and pushes within this project.
- Never force-push, rewrite shared history, change repository visibility, or delete
  remote branches without explicit authorization.
- Never commit credentials, `.env` files (except the empty `.env.example`),
  databases, backups, downloaded retailer evidence, logs, or generated model files.
- If authentication or a remote change blocks a push, preserve the local commit
  and report the precise blocker. Do not claim GitHub is synchronized until the
  remote commit has been verified.
- Git may be available as `../.tools/git/cmd/git.exe` on this Windows workspace;
  prefer `git` on PATH when available. Tool binaries are not part of this repository.
