# keel

An AI agent that moves Java code off an old API, one class at a time. The model proposes each change;
ordinary code checks it and decides whether it is done.

It is small enough to read, and it is built to show how to let a model edit code without having to
trust it.

## What happens in a run

1. Keel writes tests that record how a class behaves today, and waits for you to read and lock them.
2. The model changes the class to use the new API.
3. Keel checks the result: it builds, the locked tests pass, coverage has not dropped and nothing
   outside the plan changed. If any check fails, the class is not done.

## How it fits together

![Keel architecture](docs/architecture.svg)

## Try it

You need Git, Python 3.10+, Maven, JDK 25 and [Ollama](https://ollama.com). No paid key.

```
git clone https://github.com/vikasdubeyyy/keel
cd keel
git clone https://github.com/vikasdubeyyy/keel-sandbox sandbox
git -C sandbox switch -c practice baseline
mvn -f sandbox/pom.xml test
mvn dependency:get "-Dartifact=org.jacoco:org.jacoco.agent:0.8.14:jar:runtime"
mvn dependency:get "-Dartifact=org.jacoco:org.jacoco.cli:0.8.14:jar:nodeps"
ollama pull <model>              # pick one that supports tool calling
```

Create a file named `.env`:

```
KEEL_LLM=ollama
AGENT_MODEL=<model>
```

Then run it:

```
python main.py doctor            # says what is missing and how to fix it
python main.py baseline record
python main.py                   # every run ends with your next steps
```

Small local models fail more often; the checks still decide. Gemini, Groq and Anthropic work too:
see [choosing a model](docs/MODELS.md).

To watch the agent loop with no model at all, run `python demo_fake_llm.py`.

## Learn more

- [How it works](docs/ARCHITECTURE.md), in five diagrams
- [What it guarantees](docs/SAFETY.md), and the tests that prove it
- [Running it](docs/OPERATIONS.md): commands, outcomes and troubleshooting
- [Other agents](docs/EXTENDING.md) built on the same kernel
- [Why it is built this way](DESIGN.md)

Run the tests with `python -m unittest`.

## License

MIT, see [`LICENSE`](LICENSE).
