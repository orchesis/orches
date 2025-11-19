# Claude Code Headless & MCP 配置指南

1. **准备认证信息**
   - 复制模板：`cp automation_framework/config/claude.env.example automation_framework/config/claude.env`
   - 按需填写：
     - `ANTHROPIC_API_KEY`：Claude API Key
     - `CLAUDE_CLI_COOKIES_PATH`：浏览器导出的 cookies（供 headless CLI 使用）
     - `CLAUDE_WORKSPACE_ID`：目标 workspace ID
     - `CLAUDE_ALLOW_UNSAFE`：如需放开更多权限，可设为 `true`
   - 该文件在运行时由 `agent_runner.py` 自动读取并注入到 CLI 进程。

2. **MCP（Model Context Protocol）模板**
   - 模板文件：`automation_framework/config/mcp/claude.mcp.example.json`
   - 关键点：
     - `{{rootDir}}` 占位符会在运行时替换成临时工作区，确保文件系统与 shell server 只访问该目录。
     - 可按需追加更多 server（例如 HTTP、数据库、Git）。
   - 执行时会自动渲染到 `configs/claude-code.mcp.generated.json`（名称包含 provider），并传入 `commandTemplate` 的 `--mcp` 参数。

3. **CLI 调用模板**
   ```bash
   claude-code headless \
     --workspace {{rootDir}} \
     --input {{documents}} \
     --output {{artifacts}} \
     --mcp {{mcpConfig}} \
     --allow-all
   ```
   - 以上模板定义在 `config/framework.config.json` 中，可随时替换为你自己的调用方式（如 Bun/Node 脚本）。
   - `{{...}}` 占位符都会被 `agent_runner.py` 自动处理。

4. **授权与费用**
   - 请确保 `ANTHROPIC_API_KEY` 具备所需额度，并在外部完成充值。
   - 如需多 workspace 或多租户隔离，可在配置文件中为不同 provider 指定各自的 env/mcp 路径。


