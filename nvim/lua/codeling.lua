-- Codeling for Neovim: commands send a prompt for the lines of a range; proposals, plans and answers open as buffers.
-- :w on a proposal accepts it, closing it without writing rejects it. Talks to the daemon through codeling/nvim_bridge.py.
local M = {}
local cfg = { port = 8765, connect = false, python = nil, settings = nil }
local repo = vim.fn.fnamemodify(debug.getinfo(1, "S").source:sub(2), ":p:h:h:h")
local job, root, partial = nil, nil, ""
local n, refs, spans, busy, proposals, run, log_buf = 0, {}, {}, {}, {}, nil, nil

function M.setup(o) cfg = vim.tbl_extend("force", cfg, o or {}) end

local function join(lines) return #lines == 0 and "" or table.concat(lines, "\n") .. "\n" end
local function getlines(buf) return vim.api.nvim_buf_get_lines(buf, 0, -1, false) end
local function notify(s, level) vim.notify("codeling: " .. s, level or vim.log.levels.INFO) end

-- the log: events, streamed model output, errors, shell output
local function logbuf()
  if not (log_buf and vim.api.nvim_buf_is_valid(log_buf)) then
    log_buf = vim.api.nvim_create_buf(false, true)
    vim.api.nvim_buf_set_name(log_buf, "codeling://log")
    vim.bo[log_buf].bufhidden = "hide"
  end
  if not vim.api.nvim_buf_is_loaded(log_buf) then vim.fn.bufload(log_buf) end -- an unloaded buffer has no lines at all
  if vim.api.nvim_buf_line_count(log_buf) == 0 then vim.api.nvim_buf_set_lines(log_buf, 0, -1, false, { "" }) end
  return log_buf
end

local function log_raw(s)
  local b, count = logbuf(), nil
  count = vim.api.nvim_buf_line_count(b)
  local last = vim.api.nvim_buf_get_lines(b, count - 1, count, false)[1]
  vim.api.nvim_buf_set_lines(b, count - 1, count, false, vim.split(last .. s, "\n", { plain = true }))
  for _, w in ipairs(vim.fn.win_findbuf(b)) do vim.api.nvim_win_set_cursor(w, { vim.api.nvim_buf_line_count(b), 0 }) end
end

local function log(s) -- a line of its own
  local b = logbuf()
  local count = vim.api.nvim_buf_line_count(b)
  local fresh = vim.api.nvim_buf_get_lines(b, count - 1, count, false)[1] == ""
  log_raw((fresh and "" or "\n") .. s .. "\n")
end

local function send(m)
  if job then vim.fn.chansend(job, vim.json.encode(m) .. "\n") end
end

local function relpath(buf)
  local abs = vim.fs.normalize(vim.fn.fnamemodify(vim.api.nvim_buf_get_name(buf), ":p"))
  local r = vim.fs.normalize(root)
  if abs:sub(1, #r + 1) == r .. "/" then return abs:sub(#r + 2) end
end

local function splice(lines, s, e, new)
  local out = vim.list_slice(lines, 1, s - 1)
  vim.list_extend(out, new)
  return vim.list_extend(out, vim.list_slice(lines, e + 1, #lines))
end

local function end_run(why)
  if not run then return end
  local left = {}
  for i = run.i, #run.steps do local s = run.steps[i]; left[#left + 1] = s.edit .. " " .. s.file .. ": " .. s.task:sub(1, 60) end
  log("run " .. why .. (#left > 0 and ("; not done: " .. table.concat(left, "; ")) or ""))
  run = nil
end

local next_step

local function skip_step(why)
  if not run then return end
  log(("skipped step %d: %s"):format(run.i, why))
  run.i = run.i + 1
  next_step()
end

local function send_prompt(o)
  n = n + 1
  local ref = "nvim-" .. n
  refs[ref] = { buf = o.buf, path = o.path, lines = o.lines, tick = vim.api.nvim_buf_get_changedtick(o.buf), nested = o.nested,
                run = o.step and run or nil, lo = o.lo, hi = o.hi }
  busy[ref] = true
  send(vim.tbl_extend("force", { type = "prompt", ref = ref, path = o.path, start = o.lo, ["end"] = o.hi, mode = o.mode or "strict",
                                 edit = o.edit, prompt = o.prompt, text = join(o.lines) }, o.extra or {}))
  log(("you (%s %d-%d): %s"):format(o.edit, o.lo, o.hi, o.prompt))
  notify("working... (:CodelingLog to watch the model)")
end

local function do_step()
  local s = run.steps[run.i]
  local buf = vim.fn.bufadd(root .. "/" .. s.file)
  vim.fn.bufload(buf)
  if vim.bo[buf].modified then return skip_step(s.file .. " has unsaved changes in Neovim") end
  local lines = getlines(buf)
  local function go(found)
    local blank = true
    for _, l in ipairs(lines) do if l:match("%S") then blank = false break end end
    local base, lo, hi = vim.deepcopy(lines), nil, nil
    if s.edit == "replace" or s.edit == "delete" then
      lo, hi = found[1], found[2]
    elseif blank then
      lo, hi = 1, 1
    else -- a new definition: blank lines opened after the anchor (or at the end), the last of them locked; only the prompt sees them
      local at = found and found[2] or #lines
      local gap = s.file:match("%.py$") and { "", "" } or { "" }
      for i = 1, #gap + 1 do table.insert(base, at + 1, "") end
      lo = at + #gap + 1
      hi = lo
    end
    if #base == 0 then base = { "" } end
    local tests = s.tests or (s.symbol and "test_" .. s.symbol:match("[^.]+$")) or ""
    send_prompt({ edit = s.edit == "create" and "insert" or s.edit, buf = buf, path = s.file, lo = lo, hi = hi, lines = base, prompt = s.task,
                  step = true, extra = { step = true, use_plan = true, tests = tostring(tests) } })
  end
  if s.symbol or s.line then
    n = n + 1
    local ref = "nvim-" .. n
    spans[ref] = function(res) if type(res) == "string" then skip_step(res) else go(res) end end
    send({ type = "span", ref = ref, text = join(lines), path = s.file, symbol = s.symbol, line = s.line })
  else
    go(nil)
  end
end

next_step = function()
  if not run then return end
  if run.i > #run.steps then
    run = nil
    log("run finished")
    return notify("run finished")
  end
  local s = run.steps[run.i]
  log(("step %d/%d (%s %s): %s"):format(run.i, #run.steps, s.edit, s.file, s.task))
  if s.edit == "create" then
    run.wait = "create"
    send({ type = "file.create", path = s.file })
  else
    do_step()
  end
end

local function scratch(name, ft, lines)
  local b = vim.api.nvim_create_buf(false, true)
  vim.api.nvim_buf_set_name(b, name)
  vim.api.nvim_buf_set_lines(b, 0, -1, false, lines)
  vim.bo[b].filetype, vim.bo[b].bufhidden, vim.bo[b].modified = ft, "wipe", false
  return b
end

local function close_proposal(pb)
  local p = proposals[pb]
  if not p then return end
  p.accepted = true
  vim.schedule(function()
    if vim.api.nvim_buf_is_valid(pb) then vim.api.nvim_buf_delete(pb, { force = true }) end
  end)
end

local function accept(pb)
  local p = proposals[pb]
  local r, m = p.r, p.r.proposal
  if p.saving then return end
  if not vim.api.nvim_buf_is_valid(r.buf) or vim.api.nvim_buf_get_changedtick(r.buf) ~= r.tick then
    return notify("the source changed since the prompt; :q! and ask again", vim.log.levels.WARN) -- shortcut: no rebasing onto later edits
  end
  local nl = getlines(pb)
  if p.empty and #nl == 1 and nl[1] == "" then nl = {} end
  local after = splice(r.lines, m.start, m["end"], nl)
  if r.nested then -- a tweak inside a proposal: only that proposal's lines change
    vim.api.nvim_buf_set_lines(r.buf, 0, -1, false, after)
    return close_proposal(pb)
  end
  p.saving = true
  send({ type = "file.save", ref = m.ref, path = r.path, text = join(after), source = "proposal", summary = m.summary })
end

local function open_proposal(m)
  local r = refs[m.ref]
  if not r then return end
  r.proposal = m
  local new = vim.split(m.new_text, "\n", { plain = true })
  if new[#new] == "" then table.remove(new) end
  local ft = vim.filetype.match({ filename = r.path }) or ""
  local id = m.ref:match("%d+")
  vim.cmd("tabnew")
  local orig = vim.api.nvim_get_current_buf()
  vim.api.nvim_buf_set_lines(orig, 0, -1, false, vim.list_slice(r.lines, m.start, m["end"]))
  vim.api.nvim_buf_set_name(orig, "codeling://original-" .. id)
  vim.bo[orig].buftype, vim.bo[orig].bufhidden, vim.bo[orig].filetype, vim.bo[orig].modified, vim.bo[orig].modifiable = "nofile", "wipe", ft, false, false
  vim.cmd("diffthis")
  vim.cmd("rightbelow vnew")
  local pb = vim.api.nvim_get_current_buf()
  vim.api.nvim_buf_set_lines(pb, 0, -1, false, new)
  vim.api.nvim_buf_set_name(pb, "codeling://proposal-" .. id)
  vim.bo[pb].buftype, vim.bo[pb].bufhidden, vim.bo[pb].filetype, vim.bo[pb].modified = "acwrite", "wipe", ft, false
  vim.cmd("diffthis")
  local bar = { (r.run and run == r.run) and ("Step %d/%d  "):format(run.i, #run.steps) or "", m.flagged and "OUTSIDE HINT " or "", m.summary or "" }
  if m.malformed then bar[#bar + 1] = "  MALFORMED (" .. tostring(m.malformed) .. "): fix it, :w is refused until it compiles" end
  if m.shrinks then bar[#bar + 1] = "  WARNING: replaces most of the lines with far fewer; for adding code :q! and use :CodelingInsert" end
  bar[#bar + 1] = "   [:w accept, :q! reject]"
  vim.wo.winbar = table.concat(bar):gsub("%%", "%%%%")
  proposals[pb] = { r = r, empty = #new == 0, orig = orig }
  vim.api.nvim_create_autocmd("BufWriteCmd", { buffer = pb, callback = function() accept(pb) end })
  vim.api.nvim_create_autocmd("BufWipeout", { buffer = pb, once = true, callback = function()
    local p = proposals[pb]
    proposals[pb] = nil
    vim.schedule(function() if vim.api.nvim_buf_is_valid(p.orig) then vim.api.nvim_buf_delete(p.orig, { force = true }) end end)
    if p.accepted then return end
    log("denied")
    if r.run and run == r.run then vim.schedule(function() skip_step("denied") end) end
  end })
  notify("proposal ready: " .. (m.summary or ""))
end

local function open_plan(m)
  local r = refs[m.ref]
  if not r then return end
  vim.cmd("botright split " .. vim.fn.fnameescape(root .. "/" .. m.file))
  local pb = vim.api.nvim_get_current_buf()
  vim.bo[pb].bufhidden = "wipe"
  vim.wo.winbar = "Plan: edit it, :w approves it and finds where each step goes, :q rejects"
  local approved = false
  vim.api.nvim_create_autocmd("BufWritePost", { buffer = pb, callback = function()
    if approved then return end
    approved = true
    local text = join(getlines(pb))
    send({ type = "plan.save", path = m.file, text = text })
    log("plan approved; finding where each part goes")
    send_prompt({ edit = "locate", buf = r.buf, path = r.path, lo = r.lo, hi = r.hi, lines = r.lines, prompt = text })
  end })
  vim.api.nvim_create_autocmd("BufWipeout", { buffer = pb, once = true, callback = function() if not approved then log("plan denied") end end })
  notify("plan ready (" .. m.file .. ")")
end

local handlers = {}
function handlers.event(m) log(m.text) end
function handlers.stream(m) log_raw(m.text) end
function handlers.span(m) local cb = spans[m.ref]; spans[m.ref] = nil; if cb then cb(m.result) end end
function handlers.proposal(m) busy[m.ref] = nil; open_proposal(m) end
function handlers.plan(m) busy[m.ref] = nil; log("plan written to " .. m.file); open_plan(m) end
function handlers.steps(m)
  busy[m.ref] = nil
  run = { steps = m.steps, i = 1 }
  next_step()
end
function handlers.answer(m)
  busy[m.ref] = nil
  log("model: " .. m.text)
  vim.cmd("botright split")
  vim.api.nvim_win_set_buf(0, scratch("codeling://answer-" .. m.ref:match("%d+"), "markdown", vim.split(m.text, "\n", { plain = true })))
end
function handlers.created(m)
  if run and run.wait == "create" then run.wait = nil; do_step() end
end
function handlers.saved(m)
  local r = refs[m.ref]
  if not r then return end
  vim.api.nvim_buf_call(r.buf, function() vim.cmd("silent! edit!") end) -- the file on disk is the truth now
  for pb, p in pairs(proposals) do if p.r == r then close_proposal(pb) end end
  log("saved " .. m.commit)
  notify("saved: " .. m.commit)
  if r.run and run == r.run then run.i = run.i + 1; vim.schedule(next_step) end
end
function handlers.models(m)
  vim.ui.select(m.models, { prompt = "Codeling model", format_item = function(e) return (e.id == m.current and "* " or "  ") .. e.label end }, function(e)
    if e then send({ type = "model.set", id = e.id }) end
  end)
end
function handlers.shell(m) log(m.text:gsub("%s+$", "")); log(("exit %d"):format(m.code)) end
function handlers.audit(m)
  for _, x in ipairs(m.rows) do log(("audit %s %s %s %dB"):format(x.ts, x.tool, x.outcome, x.bytes)) end
end
function handlers.no_proposal(m)
  busy[m.ref] = nil
  log("no proposal produced")
  local r = refs[m.ref]
  if r and r.run and run == r.run then skip_step("the model produced no proposal") end
end
function handlers.cancelled(m) busy[m.ref] = nil; log("stopped"); end_run("stopped") end
function handlers.error(m)
  local r = m.ref and refs[m.ref]
  busy[m.ref or ""] = nil
  log(m.text)
  notify(m.text, vim.log.levels.ERROR)
  if r then -- a refused save leaves its proposal open
    for _, p in pairs(proposals) do if p.r == r then p.saving = false end end
  end
  if not (r and r.proposal) then end_run("stopped by an error") end
end

local function handle(m) local h = handlers[m.type]; if h then h(m) end end

local function start()
  if job then return true end
  root = vim.fn.getcwd()
  local venv = repo .. "/.venv/bin/python"
  local cmd = { cfg.python or (vim.fn.executable(venv) == 1 and venv or "python3"), "-m", "codeling.nvim_bridge", root, "--port", tostring(cfg.port) }
  if cfg.connect then table.insert(cmd, "--connect") end
  if cfg.settings then vim.list_extend(cmd, { "--settings", cfg.settings }) end
  partial = ""
  job = vim.fn.jobstart(cmd, {
    cwd = repo, env = { PYTHONPATH = repo },
    on_stdout = function(_, data)
      data[1] = partial .. data[1]
      partial = table.remove(data)
      for _, l in ipairs(data) do
        if l ~= "" then
          vim.schedule(function()
            local ok, m = pcall(vim.json.decode, l, { luanil = { object = true, array = true } })
            if ok then handle(m) else log(l) end
          end)
        end
      end
    end,
    on_stderr = function(_, data) vim.schedule(function() for _, l in ipairs(data) do if l ~= "" then log(l) end end end) end,
    on_exit = function(_, code) vim.schedule(function() job = nil; end_run("stopped: the bridge exited"); log("bridge exited (" .. code .. ")") end) end,
  })
  if job <= 0 then
    job = nil
    notify("could not start " .. cmd[1], vim.log.levels.ERROR)
    return false
  end
  vim.api.nvim_create_autocmd("VimLeavePre", { once = true, callback = function()
    if job then vim.fn.chanclose(job, "stdin"); if vim.fn.jobwait({ job }, 3000)[1] == -1 then vim.fn.jobstop(job) end end
  end })
  return true
end

-- commands
function M.prompt(edit, lo, hi, text, bang)
  if not start() then return end
  local buf = vim.api.nvim_get_current_buf()
  local nested = proposals[buf]
  local path = nested and nested.r.path or relpath(buf)
  if not path then return notify("this buffer is not a file inside " .. root, vim.log.levels.WARN) end
  if edit:match("^plan") and vim.bo[buf].modified and not nested then return notify("save first (:w): the plan's steps open and save files", vim.log.levels.WARN) end
  send_prompt({ edit = edit, buf = buf, path = path, lo = lo, hi = hi, lines = getlines(buf), prompt = text, mode = bang and "highlight" or "strict", nested = nested ~= nil })
end

function M.shell(cmd)
  if not start() then return end
  n = n + 1
  log("$ " .. cmd)
  send({ type = "shell", ref = "nvim-" .. n, cmd = cmd })
end

function M.stop()
  for ref in pairs(busy) do send({ type = "cancel", ref = ref }) end
  end_run("stopped by you")
end

function M.force() for ref in pairs(busy) do send({ type = "force", ref = ref }) end end

function M.log()
  vim.cmd("botright split")
  vim.api.nvim_win_set_buf(0, logbuf())
  vim.api.nvim_win_set_cursor(0, { vim.api.nvim_buf_line_count(logbuf()), 0 })
end

function M.set_model(id)
  if start() then send(id and { type = "model.set", id = id } or { type = "models.get" }) end
end

function M.send(m) if start() then n = n + 1; send(vim.tbl_extend("force", { ref = "nvim-" .. n }, m)) end end

return M
