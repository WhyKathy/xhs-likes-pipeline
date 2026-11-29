#!/bin/sh
#
# 提交前闸门（路径）：拦住私有数据与内部文档。
#
# .gitignore 只是"默认不跟踪"，`git add -f` 一句就能绕过，而这种失误不可逆——
# 一旦 push 到公开仓库，采集素材、cookie、内部文档就进了别人的 clone。
#
# 被 pre-commit 调用，读暂存区而不是参数：
#   pre-commit run --files ...  时仍然以"将要提交的内容"为准。
#
# 只用 POSIX sh + git，不依赖 bash/zsh；不做中文路径输出，避免编码差异。

set -u

blocked=$(
  git diff --cached --name-only --diff-filter=ACMR |
  grep -Ei '(^|/)data/|(^|/)internal/|(^|/)meta\.json$|(^|/)comments\.md$|(^|/)raw_text\.md$|(^|/)ocr_text\.md$|(^|/)detail\.html\.gz$|(^|/)queue\.sqlite|(^|/)runtime\.json$|(^|/)\.env($|\.)|(^|/)cookies?[^/]*$|(^|/)browser-profile/|\.pem$|\.key$|(^|/)credentials\.json$|\.log$'
) || true

if [ -n "$blocked" ]; then
  printf '\n[pre-commit] 拒绝提交：以下路径属于私有数据、凭证或内部文档\n\n' >&2
  printf '%s\n' "$blocked" | sed 's/^/  - /' >&2
  printf '\n这些内容一旦推到公开仓库就收不回来了。\n' >&2
  printf '如果确认某一条可以公开，请先把文件移出私有目录并改名，而不是用 --no-verify。\n\n' >&2
  exit 1
fi

exit 0
