# How learning works

The system under learning (SUL) is the API, protocol implementation, or CLI that Otchri observes. The AI agent
writes the adapter and mapper and loads them into Otchri through MCP.

```mermaid
stateDiagram-v2
    state "AI agent prepares the adapter and mapper" as Setup
    state "Otchri learns a Mealy machine" as Learning
    state Learning {
        state "Choose an abstract input sequence" as Query
        state "Adapter resets the SUL" as Reset
        state "SUL processes a concrete input" as Step
        state "Mapper turns the response into an output symbol" as Map
        state "Build or check the hypothesis" as Hypothesis

        [*] --> Query
        Query --> Reset: Live query from reset
        Reset --> Step: Adapter sends the first input
        Step --> Map: SUL returns a raw response
        Map --> Step: Adapter sends the next input
        Map --> Hypothesis: Sequence complete and trace stored
        Query --> Hypothesis: Reuse stored observations
        Hypothesis --> Query: More evidence needed or counterexample found
        Hypothesis --> [*]: Checks complete
    }
    state "AI agent reviews the learned model" as Review

    [*] --> Setup
    Setup --> Learning: Start the learning job over MCP
    Learning --> Setup: Refine the abstraction using reported evidence
    Learning --> Review: Return the model and job status over MCP
    Review --> [*]
```
