# CalmCards on k3s

Kustomize manifests for deploying CalmCards into its own `calmcards` namespace on a single-node k3s cluster (`5.78.80.1`, default `local-path` StorageClass) exposed over HTTPS at `https://cards.numenbit.com` via Traefik Ingress and `cert-manager` (`letsencrypt-http` ClusterIssuer), with secure cookies enabled (`ALLOW_INSECURE_COOKIES: "false"`, `TRUSTED_PROXY_COUNT: "1"`, `PREFERRED_URL_SCHEME: "https"`, `PUBLIC_BASE_URL: "https://cards.numenbit.com"`).

Prerequisites:
- DNS `A` record for `cards.numenbit.com` pointing to `5.78.80.1`.
- Traefik enabled on ports `80` and `443` (Traefik serves `5.78.80.1`, while `Service/calmcards` stays an internal `ClusterIP` service).
- `cert-manager` installed with the `letsencrypt-http` `ClusterIssuer` for HTTP-01 ACME challenges.

## 1. Create the secret

`k8s/secret.example.yaml` is intentionally excluded from `k8s/kustomization.yaml` so re-applying the manifests never overwrites the live `SECRET_KEY`.

Create the namespace and generate `calmcards-secret` once:

```bash
sudo k3s kubectl apply -f k8s/namespace.yaml
sudo k3s kubectl create secret generic calmcards-secret -n calmcards \
  --from-literal=SECRET_KEY="$(openssl rand -hex 32)"
```

## 2. Apply the manifests

```bash
sudo k3s kubectl apply -k k8s/
sudo k3s kubectl rollout status -n calmcards deployment/calmcards
```

If updating an existing deployment after changing `k8s/configmap.yaml`, restart the deployment so Gunicorn picks up the new environment variables:

```bash
sudo k3s kubectl rollout restart -n calmcards deployment/calmcards
```

## 3. Open the firewall (if using UFW)

Both `80/tcp` (needed for HTTP-01 ACME challenges) and `443/tcp` (HTTPS traffic) must be open:

```bash
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
```

Verify the Ingress, TLS certificate (`calmcards-tls`), and health endpoint:

```bash
sudo k3s kubectl get ingress,certificate -n calmcards
curl -fsS https://cards.numenbit.com/api/health
```

## 4. Initialize and manage CalmCards via `kubectl exec`

Create the owner account (prompts interactively for username and password):

```bash
sudo k3s kubectl exec -it -n calmcards deployment/calmcards -- uv run --no-sync calmcards init
```

Reset the owner password later:

```bash
sudo k3s kubectl exec -it -n calmcards deployment/calmcards -- uv run --no-sync calmcards password
```

Add a flashcard from the CLI:

```bash
sudo k3s kubectl exec -n calmcards deployment/calmcards -- uv run --no-sync calmcards add \
  --front "What is spaced repetition?" \
  --back "A review schedule that expands over time." \
  --tags "learning,memory"
```

## 5. Ingress, TLS, and Cookie Security Notes

- `k8s/ingress.yaml` routes `cards.numenbit.com` via `ingressClassName: traefik` on the `websecure` entrypoint with TLS enabled, using `cert-manager.io/cluster-issuer: letsencrypt-http` to issue and store the certificate in `calmcards-tls`.
- `k8s/service.yaml` is a plain internal `ClusterIP` service so Traefik owns `5.78.80.1` ports `80` and `443`.
- `k8s/configmap.yaml` enables secure cookies (`ALLOW_INSECURE_COOKIES: "false"`), trusts Traefik's `X-Forwarded-*` headers (`TRUSTED_PROXY_COUNT: "1"`), and sets `PREFERRED_URL_SCHEME: "https"` and `PUBLIC_BASE_URL: "https://cards.numenbit.com"`.
