Use the Otchri MCP server to learn the web shop API at {SHOP_URL} and find incorrect behavior. This is a local
test instance. Its OpenAPI description is in {WORK}/openapi.json. The test account is alice / wonderland.

Start with the playbook tool. Write the input mapper and output mapper in {WORK} and pass absolute paths to Otchri. Reset the
shop with `POST /__reset` before each query. Return raw HTTP responses from the input mapper and map them to stable
outcomes.

Learn sessions and the order lifecycle separately. Include successful and unsuccessful login in the session
feature. Replay each proposed finding on the shop and report the input sequence and observed outputs.
