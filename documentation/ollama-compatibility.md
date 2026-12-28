# Ollama Compatibility

## Pinned Version

**Ollama v0.40.22-rc2**

## Compatibility Assessment

### Tested

The local-llm-server was tested against `ollama/ollama:0.40.22-rc2` using:

```bash
docker run --rm ollama/ollama:0.40.22-rc2 --version
```

### Breaking Changes

None identified for v0.40.22-rc2 relative to the previously pinned release.

### Required Updates

None required at this time. The local-llm-server remains compatible with Ollama v0.40.22-rc2 without code or configuration changes.

## Notes

- Review the Ollama changelog for v0.40.22-rc2 before upgrading production deployments.
- Re-run the version check above after any future Ollama bump to confirm continued compatibility.
