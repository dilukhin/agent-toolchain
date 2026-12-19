// Только для одноразового профиля. Заявка не содержит ответа владельца.
import path from "node:path"
import {endpoint, root} from "./binding.js"

const refused = "Запуск не подтверждён. Не повторяйте автоматически."

async function send(route, data, signal) {
  const response = await fetch(endpoint + route, {
    method: "POST", body: JSON.stringify(data), redirect: "error", signal
  })
  if (!response.ok) throw Error(refused)
  return response.json()
}

export default {
  id: "agent-toolchain.trial173",
  async setup(ctx) {
    if (ctx.app.version !== "2.4.6" || path.relative(root, ctx.location.directory) ||
        path.relative(root, ctx.location.project.directory)) throw Error(refused)
    await ctx.tool.transform(tools => {
      for (const name of ["process_spec", "trial_python", "trial_bash", "trial_powershell"]) {
        if (tools.get(name)) throw Error(refused)
        const properties = {
          [name === "process_spec" ? "program" : "code"]: {type: "string"}, argv: {type: "array", items: {type: "string"}},
          cwd: {type: "string"}, stdin_utf8: {type: "string"}, timeout_seconds: {type: "integer"}
        }
        tools.add({
          name,
          description: "Учебное действие. Код, аргументы и ввод передаются раздельно.",
          options: {codemode: false},
          input: {type: "object", properties, required: Object.keys(properties), additionalProperties: false},
          async execute(input, call) {
            if (call.agent !== "build" || call.codemode || call.automation || call.signal.aborted)
              throw Error(refused)
            const data = {name, session: call.sessionID, message: call.messageID, id: call.id, input}
            try {
              const {resource} = await send("/prepare", data, call.signal)
              await ctx.permission.assert({sessionID: call.sessionID, agent: call.agent,
                action: name, resources: [resource], save: [],
                source: {type: "tool", messageID: call.messageID, id: call.id}})
              if (call.signal.aborted) throw Error(refused)
              return {content: JSON.stringify(await send("/consume", data, call.signal))}
            } catch {
              throw Error(refused)
            }
          }
        })
      }
    })
  }
}
