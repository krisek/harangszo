Secrets live here and are git-ignored (only *.example.yaml is tracked).

    cp postgres-secret.example.yaml postgres-secret.yaml   # then edit the password
    kubectl -n harangszo apply -f secrets/postgres-secret.yaml
