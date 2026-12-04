# Contributing

1. Fork, branch, and keep the diff small.
2. Do not add dependencies: the backend is Python standard library only and the frontend
   is vanilla JS with no build step.
3. Run `python3 -m py_compile app.py` before pushing, and smoke-test the endpoint you
   touched (`curl -s localhost:8088/healthz`).
4. Never commit secrets, tokens, IP addresses, server names or personal data.
5. Describe the change and how you verified it in the pull request.
