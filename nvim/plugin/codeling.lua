if vim.g.loaded_codeling then return end
vim.g.loaded_codeling = true

local function edit_command(name, edit, opts)
  vim.api.nvim_create_user_command(name, function(o)
    local function go(text) if text and text ~= "" then require("codeling").prompt(edit, o.line1, o.line2, text, o.bang) end end
    if o.args ~= "" then go(o.args)
    elseif edit == "delete" then go("Delete these lines.")
    else vim.ui.input({ prompt = name .. ": " }, go) end
  end, vim.tbl_extend("force", { range = true, bang = true, nargs = "*" }, opts or {}))
end

edit_command("CodelingReplace", "replace")
edit_command("CodelingInsert", "insert")
edit_command("CodelingDelete", "delete")
edit_command("CodelingAsk", "ask")
edit_command("CodelingGrepFile", "grep_file")
edit_command("CodelingGrepCodebase", "grep_codebase")
edit_command("CodelingPlanFile", "plan_file")
edit_command("CodelingPlanCodebase", "plan_codebase")

local function simple(name, fn, opts) vim.api.nvim_create_user_command(name, function(o) fn(o) end, opts or {}) end
simple("CodelingShell", function(o) require("codeling").shell(o.args) end, { nargs = "+" })
simple("CodelingStop", function() require("codeling").stop() end)
simple("CodelingForce", function() require("codeling").force() end)
simple("CodelingLog", function() require("codeling").log() end)
simple("CodelingNewSession", function() require("codeling").send({ type = "session.clear" }) end)
simple("CodelingAudit", function() require("codeling").send({ type = "audit.get" }) end)
simple("CodelingSetModel", function(o) require("codeling").set_model(o.args ~= "" and o.args or nil) end, { nargs = "?" })
