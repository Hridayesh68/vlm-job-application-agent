# VLM-Powered Job Application Agent

**Tech Stack:** Playwright, JavaScript, Cloud VLM, BGE-Reranker, Ollama (`stheno-8k`)

## Overview
- Architected an unbreakable web automation pipeline using Playwright and cloud-based Vision-Language Models to visually navigate dynamic job boards without relying on HTML/DOM selectors.
- Implemented Set-of-Mark (SoM) JavaScript injection to overlay unique numeric bounding boxes on UI elements, enabling the VLM to dictate accurate X/Y click coordinates.
- Built a semantic matching engine (`BGE-Reranker`) to evaluate job descriptions against resume embeddings, automatically triggering a local LLM to generate highly tailored screening answers.
