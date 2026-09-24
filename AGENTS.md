# MUI Project Agent Instructions

## Private milestone backup

- Standing user authorization: after each completed milestone is committed, push all local project branches and version tags to the private GitHub backup `private-backup` (`https://github.com/chaoshengsc/medical-imaging-workstation-private-backup`). Verify the remote refs before reporting the stage as backed up.
- This authorization applies only to `private-backup`. Do not push to the public `origin` unless the user explicitly requests that specific push.
- Back up Git-tracked project work only. Do not upload patient images or datasets, downloaded research weights, ignored experiment outputs/caches, or credentials.
