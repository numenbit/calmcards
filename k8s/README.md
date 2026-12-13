# CalmCards on k3s

Kustomize manifests for deploying CalmCards into its own `calmcards` namespace on a single-node k3s cluster (`5.78.80.1`, default `local-path` StorageClass, `traefik` and `servicelb` disabled).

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

## 3. Open the firewall (if using UFW)

```bash
sudo ufw allow 80/tcp
```

Verify the service is responding:

```bash
curl -fsS http://5.78.80.1/api/health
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

## 5. Switching to HTTPS + Ingress/Gateway later

When you attach a domain name and TLS termination in front of CalmCards:

1. Remove `externalIPs` from `k8s/service.yaml` so `calmcards` stays a plain internal `ClusterIP` Service.
2. Update `k8s/configmap.yaml`:
   - `ALLOW_INSECURE_COOKIES: "false"`
   - `TRUSTED_PROXY_COUNT: "1"`
   - `PREFERRED_URL_SCHEME: "https"`
3. Add an `Ingress` or Gateway API `HTTPRoute` with TLS routing HTTPS traffic for your domain to `calmcards:80` (and allow `443/tcp` in UFW if needed).
4. Re-apply and restart the Deployment so Gunicorn picks up the updated environment variables:

```bash
sudo k3s kubectl apply -k k8s/
sudo k3s kubectl rollout restart -n calmcards deployment/calmcards
```
