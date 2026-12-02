exclude := '^apps/authelia/configuration\.yml$'

fmt:
    git ls-files '*.yaml' '*.yml' | grep -Ev '{{exclude}}' | xargs kustofmt --include-sops -w

check:
    git ls-files '*.yaml' '*.yml' | grep -Ev '{{exclude}}' | xargs kustofmt --include-sops -l
    gitleaks detect
