# Other tools that share a card, and when to choose them

BASTION is one of several tools that share a graphics card between programs. This page helps
you find the one that fits.

**How far to trust it.** What it says about other projects comes from their own pages, which
an AI tool read for me in December 2026. None of the programs was run for it. They may have
changed since, so go by their page and not by this one. If something about your project is
wrong here, please
[open an issue](https://github.com/cypwin/bastion/issues).

## Start with what you need

| You have | Look at | Why |
|---|---|---|
| One person, one card | [Ollama](https://ollama.com) alone | It queues requests and estimates whether a model fits beside the ones already loaded. A model too big for the card is split between the card and normal memory. `OLLAMA_MAX_LOADED_MODELS=1` stops models from crowding each other |
| Many requests at once for one model | [vLLM](https://github.com/vllm-project/vllm), or Ollama with `OLLAMA_NUM_PARALLEL` set | BASTION sends a model one request at a time |
| llama.cpp or vLLM servers that start and stop on demand | [llama-swap](https://github.com/mostlygeek/llama-swap) | BASTION can't do that yet. When several models may run at once, llama-swap goes by the groups, sets or sizes you declare. llama.cpp's own server can also load and swap several models by itself |
| Several machines | [GPUStack](https://github.com/gpustack/gpustack) or [Ray Serve](https://docs.ray.io/en/latest/serve/index.html) | BASTION looks after one card in one machine |
| Several programs that share one card through Ollama | BASTION | A fixed memory budget, a limit on swaps, and no new work while the card can't be read, mostly without changing those programs |

## Small projects that queue work for one card

Each of these does something that BASTION doesn't:

| Project | What it does |
|---|---|
| [gpuq](https://github.com/spunwave/gpuq) | Holds requests for Ollama, llama.cpp, vLLM, llama-swap and ComfyUI, on NVIDIA and AMD cards |
| [Berth](https://github.com/T-Crypt/berth) | Gives the card to one program at a time, for a minimum turn if you set one |
| [ollama-gpu-scheduler](https://github.com/keuranos/ollama-gpu-scheduler) | Can stand in front of several Ollama servers |
| [gpu-queue](https://github.com/amih/gpu-queue) | Puts ComfyUI and command-line tools in the same line as Ollama |
| [ollama_smart_proxy](https://github.com/lasdem/ollama_smart_proxy) | Makes a big swap wait longer than a small one |

The first four also look at the card's memory before they start work. Without a reading, gpuq
holds back jobs with a declared size, and ollama-gpu-scheduler starts no new load.

## Small projects that slow down swaps

| Project | How |
|---|---|
| [vram-governor](https://github.com/Someone0070/vram-governor) | Keeps a model for a minimum time after loading it |
| [local-agent-swap](https://github.com/TimOverkamp/local-agent-swap) | A cooldown for each model |
| [llama-proxy](https://github.com/elmapache1620/llama-proxy) | A cooldown for each model |
| [lschedaemon](https://github.com/MichaelHultquist/lschedaemon) | Limits against swapping back and forth |
