# aetosone-ai-agent

The AetosOne agent for Home Assistant, as an app (add-on).

- [AetosOne AI Agent](aetosone_ai_agent/DOCS.md): watches the whole home and runs fans, lights, AC and ambient lighting.

## Develop

```
pip install -r tests/requirements.txt
pytest
```

The tests in `e2e/` build nothing themselves: they start a built image next to a real Home Assistant and use the
dashboard in a browser. They need Docker.

```
docker build -t aetosone-ai-agent:test aetosone_ai_agent
pip install -r e2e/requirements.txt && playwright install chromium
pytest e2e
```

GitHub Actions runs everything on every pull request. A new `version` on `main` of the public repository is released
once all tests pass.

Powered by [www.aetostechlabs.com](https://www.aetostechlabs.com)
