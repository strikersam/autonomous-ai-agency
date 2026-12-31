# Spike Report: DrawerLLM Evaluation

**Date:** 2025-01-15  
**Status:** Draft  
**Source:** Lobsters link about DrawerLLM (https://lobste.rs/s/drawerllm)  
**Trust:** Untrusted-external — Lobsters page returned HTTP 404; YazLabs case study could not be parsed; findings inferred from Hacker News snippet only.

## Summary

DrawerLLM is described as an always-on local OpenAI-compatible LLM server for Android. This spike evaluates its architecture, relevance to the local-llm-server project, potential improvements, and provides a recommendation. Because the primary Lobsters link could not be retrieved and the YazLabs case study page could not be parsed, all architectural details below are inferred from a Hacker News Show HN snippet rather than verified from the original source.

## Architecture (inferred, unverified)

- **Platform:** Android (always-on local server)
- **API compatibility:** OpenAI-compatible REST API
- **Deployment:** Mobile/edge, runs locally on device
- **Inference engine:** Not verified
- **Supported model formats:** Not verified
- **Quantization support:** Not verified
- **Hardware acceleration:** Not verified (likely Android NNAPI / GPU delegate)
- **Memory footprint:** Not verified
- **Concurrency model:** Not verified
- **License:** Not verified
- **Maturity:** Early-stage (Show HN announcement)

## Relevance to local-llm-server

DrawerLLM is relevant as a reference point for:
- Running an OpenAI-compatible LLM server on resource-constrained mobile/edge hardware.
- "Always-on" local inference patterns that could inform desktop/local server designs.
- Android-specific deployment considerations (background service, power management, thermal constraints).

However, local-llm-server targets desktop/server environments, so direct code reuse is limited. The main value is architectural comparison and mobile-edge insights.

## Potential Improvements (for local-llm-server, inspired by DrawerLLM concept)

- Investigate Android/mobile deployment targets for local-llm-server to expand edge reach.
- Explore "always-on" low-power inference modes for laptop/desktop use.
- Compare OpenAI-compatible API surface design with DrawerLLM's approach once primary sources are available.
- Evaluate quantization strategies suitable for mobile-class hardware that could benefit low-end desktop deployments.

## Recommendation

Do not adopt DrawerLLM code directly at this time. The project appears Android-specific and early-stage. Instead:
1. Retrieve the Lobsters page (https://lobste.rs/s/drawerllm) and the YazLabs case study (https://yazlabs.com/case-studies/drawerllm/) to verify architectural claims.
2. If verified, document DrawerLLM as a mobile-edge reference architecture in the local-llm-server docs.
3. Consider mobile/edge porting only after confirming license compatibility and technical fit.

## References

- Lobsters link (could not be fetched): https://lobste.rs/s/drawerllm
- YazLabs case study (could not be parsed): https://yazlabs.com/case-studies/drawerllm/
- Hacker News Show HN snippet (secondary, unverified): "Show HN: DrawerLLM – Always-on local OpenAI-compatible LLM server for Android"

## Verification Notes

- Lobsters URL returned HTTP 404 Not Found.
- YazLabs case study returned HTTP 200 but no meaningful content could be extracted (likely JavaScript-rendered).
- No GitHub repository or primary source was located via web search.
- All architectural fields marked "Not verified" require confirmation from primary sources before any implementation decisions.
