# Northmere Instruments

Custom nodes for ComfyUI, developed by [Northmere Studio](https://github.com/NorthmereStudio).

## Dynamic Prompt

Dynamic Prompt generates a `STRING` from a prompt containing randomized choices, conditions, and reusable definitions. Randomization is seeded for reproducibility.

Choices can be nested and weighted:

```text
{red | blue}
{small | {medium | large}}
{red @3 | blue @1}
```

Shared decisions, tags, constraints, and preferences allow different parts of a prompt to remain consistent:

```text
choose outfit = {casual | formal}
require day -> !flash
prefer window & soft * 4

Portrait ?outfit.casual{in a shirt}?outfit.formal{in a jacket}.
{window => by a window | day => outside}, {soft => soft light | flash => flash}.
```

The language also supports reusable templates, typed constants, functions, and expressions.

See the [Dynamic Prompt Language Reference](docs/dynamic_prompt_language_reference.md) for the full syntax.

## LoRA Envelope

LoRA Envelope varies the strength of a model-only LoRA over the denoising process, rather than applying a fixed strength throughout.

Connect it between **Load Diffusion Model** and **KSampler**.

## Installation

Clone the repository into `ComfyUI/custom_nodes/`. If installing from an archive, it includes the `ComfyUI-NorthmereInstruments/` directory.

Restart ComfyUI and refresh the browser to load the nodes.

## License

This project is licensed under the MIT License.
