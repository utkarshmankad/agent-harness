# Docker images

For every image that you deploy, add a line to `harness.yaml` on a `harness/*` branch:

```yaml
images:
  api: services/api      # name: folder
```

That folder needs two files. Until the first of them exists, the image counts as planned and nothing is checked. Once they are on `main`, only a `harness/*` branch can take the image out again, by removing its line. The folder is also all that the build can see, so for an image that needs the whole repository, use `.` and put both files at the top.

## `Dockerfile`

```dockerfile
FROM python:3.14-alpine@sha256:... AS build
COPY . /src
RUN pip install --no-cache-dir --target /app /src

FROM python:3.14-alpine@sha256:...
RUN apk upgrade --no-cache && pip uninstall -y pip
COPY --from=build /app /app
ENV PYTHONPATH=/app
USER 10001
CMD ["python", "-m", "my_product"]
```

- **Every base image has its tag and digest.** `docker buildx imagetools inspect python:3.14-alpine` shows the digest. Dependabot renews both.
- **Install the system's updates,** with `apk upgrade` or `apt-get upgrade`. Even new official images have known holes that are fixed already, and the gate refuses those.
- **Run as a number, not a name.** Kubernetes cannot tell whether a name is an administrator.
- **Leave out what the product does not need,** such as `pip` or a compiler. Less inside means fewer vulnerabilities.
- **Keep files out with a `.dockerignore`** beside it, at least `.git` and `.env`. On your machine the build also sees files that Git ignores.
- No `# syntax=` line, no `ONBUILD`, no links and no `<<` text: the gate reads only the simple form. `scratch` as the last image is refused, because the scanner can find nothing in it. Use a `distroless` one.

## `image-test.sh`

Starts the image that it gets as `$1`, and checks one real answer:

```bash
box=$(docker run -d --read-only --cap-drop ALL "$1")
trap 'docker rm -f "$box" >/dev/null' EXIT
for _ in $(seq 30); do
  docker exec "$box" wget -qO- http://127.0.0.1:8080/health | grep healthy && exit 0
  sleep 1
done
docker logs "$box"
exit 1
```

It runs with Bash in that folder, for at most 10 minutes. It runs first with an empty image, and must fail then. It is also the place for tests that need Docker: start a database beside the image with `docker run` or `docker compose`, and remove everything in the `trap`.

## What happens

`./verify` does the same on your machine when Docker is running. Otherwise it says so, and CI does it. To check one image: `./verify --only image:api`

1. Build it.
2. Look at its settings: it may not run as administrator.
3. Scan it for known vulnerabilities, and for secrets in files, variables and build steps, also in files that a later step deletes. An accepted vulnerability goes into `.trivyignore.yaml`, as for packages.
4. Only when all of that passed: run `image-test.sh`.

A release does all but the last step, which the gate of `main` has done for the same commit.

Nothing is published yet. Do not deploy an image from such a run: its test could have changed it.
