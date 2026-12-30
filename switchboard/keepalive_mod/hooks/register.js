const TICK = 60 * 1000
const LAPSED = 58 * 60 * 1000
const PROMPT = 'Automated cache keepalive, not a user request. Reply with exactly: ok'

let settings
let model
let turnAt
let warmAt
let stopped = true
let busy = false

async function isOn($) {
  if (!(await $.fs.exists(settings.switch))) return settings.enabled
  return JSON.parse(await $.fs.read(settings.switch)).enabled
}

async function record($, line) {
  const path = `${settings.logs}/${await $.session.id()}.jsonl`
  const old = (await $.fs.exists(path)) ? await $.fs.read(path) : ''
  await $.fs.write(path, old + JSON.stringify(line) + '\n')
}

async function ping($) {
  const now = await $.clock.now()
  if (now - warmAt >= LAPSED || now - turnAt >= settings.for_hours * 3600 * 1000) {
    stopped = true
    return
  }
  if (now - warmAt < settings.after_minutes * 60 * 1000 || !(await isOn($))) return
  const turn = turnAt
  const { isAnswered, reason, usage } = await $.model.fork({ prompt: PROMPT })
  if (reason === 'nothing-to-fork') {
    stopped = true
    return
  }
  await record($, { type: 'ping', timestamp: new Date(now).toISOString(), model, isAnswered, reason, usage })
  if (turnAt !== turn) return
  if (usage.cache_creation_input_tokens > usage.cache_read_input_tokens) stopped = true
  else if (usage.cache_read_input_tokens > 0) warmAt = now
}

export const register = (on) => {
  on('session.start', async ($, e, next) => {
    const given = await $.env.get('SB_KEEPALIVE')
    if (given && !settings) {
      settings = JSON.parse(given)
      $.clock.every(TICK, async () => {
        if (stopped || busy) return
        busy = true
        try {
          await ping($)
        } finally {
          busy = false
        }
      })
    }
    return next(e)
  })

  on('turn.step', async function* ($, e, next) {
    if (e.agentId === undefined) {
      turnAt = warmAt = await $.clock.now()
      model = e.model
      stopped = false
    }
    return yield* next(e)
  })

  on('session.compact', async ($, e, next) => {
    const done = await next(e)
    if (e.agentId === undefined && e.trigger !== 'precompute') stopped = true
    return done
  })
}
