# Harangszó

Nearby Lutheran services (istentisztelet) finder.

- `webapp/` FastAPI + htmx app, Dockerfile (arm64+amd64 image on ghcr.io/krisek/harangszo)
- `helm/harangszo/` chart: webapp + PostGIS StatefulSet (`openebs-hostpath`)
- `tools/` (git-ignored, local only) data scraper / pipeline
- `secrets/` git-ignored; see `secrets/README.md`

## Deploy

    kubectl -n harangszo apply -f secrets/postgres-secret.yaml
    helm upgrade --install harangszo helm/harangszo -n harangszo \
      --set ingress.enabled=true --set ingress.host=<host>

The chart creates the schema (`helm/harangszo/files/schema.sql`, a copy of
`webapp/schema.sql` - keep them in sync) on first Postgres start. Data is
loaded separately (alpha: dump/restore from the local instance).

## Release

Bump `version`/`appVersion` in `helm/harangszo/Chart.yaml`, then tag `vYYYY.MM.DD`.
The tag must equal the chart version or CI fails.
