"""Task-local effort selection. Never changes another agent or the saved dial."""
from .. import db, store
from . import toolkit

LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
PROMPT = ('Auto model effort is enabled. First read the current model and effort in the runtime context, '
          'then read the assigned task and assess whether its effort needs changing before substantive work. '
          'If the current effort is sufficient, proceed with the task without a selection-only reply. '
          'Otherwise call set_effort with the lowest level that can complete it reliably and a short reason. '
          'Avoid wasting tokens; increase for difficult reasoning and decrease for routine work. '
          'Follow the tool result: when it requests a handoff, return control with a brief selection note; '
          'the runner automatically resumes the original task at the selected effort. '
          'Once resumed, complete that task without another selection-only reply or waiting for the user. '
          'Effort selection is never task completion.')

def request_system(system, agent, provider, model):
    """Prepend fresh execution context after route resolution, for every Auto agent.

    Report the requested dial honestly: adapters can map it or fall back when a
    model does not support effort, so it is not proof of provider-side execution.
    Do not persist the prefix in the conversation or agent's saved instructions.
    """
    if not agent or agent.get('effort') != 'auto':
        return system
    from ..providers import effort
    level = effort.current() or 'low'
    return (f'[GrokPot runtime context]\nCurrent model: {provider}:{model}\n'
            f'Effort mode: Auto\nCurrent task effort: {level} (requested; provider support may map or omit it).\n'
            f'{PROMPT}\n[/GrokPot runtime context]\n\n{system}')

async def select_effort(ctx, args):
    current = await db.run_db(store.get_agent, ctx.agent_id)
    if not current or current.get('effort') != 'auto' or ctx.agent.get('effort') != 'auto':
        return '[error] Effort selection is available only when this agent is set to Auto.'
    level = str(args.get('level') or '').strip().lower()
    reason = str(args.get('reason') or '').strip()
    if level not in LEVELS or not reason or len(reason) > 500:
        return '[error] Choose low, medium, high, xhigh or max and provide a brief reason (up to 500 characters).'
    old = ctx.scratch.get('auto_effort', 'low')
    if old != level and int(ctx.scratch.get('effort_changes', 0)) >= 4:
        return '[error] Effort change limit reached for this task; finish at the current effort.'
    first_selection = not ctx.scratch.get('effort_assessed')
    ctx.scratch['auto_effort'] = level
    ctx.scratch['effort_assessed'] = True
    if old != level:
        ctx.scratch['effort_changes'] = int(ctx.scratch.get('effort_changes', 0)) + 1
    # A first selection of the default low effort still produces a selection-only
    # native turn. Resume it too, but do not loop on repeated identical selections.
    if first_selection or old != level:
        ctx.scratch['effort_continue'] = True
    if ctx.scratch.get('effort_continue'):
        return f'Effort selected: {level}. Return control now; the runner will automatically resume the original task at this effort. Do not finish the task with this selection note.'
    return f'Effort selected: {level}; already active. Continue and complete the original task now without another selection-only reply.'

toolkit.register({
    'name': 'set_effort',
    'description': 'In Auto mode, choose task effort without changing the saved Auto setting. Use the lowest sufficient level. Follow the tool result for automatic handoff, then complete the original task; effort selection is not task completion.',
    'parameters': {'type': 'object', 'properties': {'level': {'type': 'string', 'enum': list(LEVELS)}, 'reason': {'type': 'string', 'maxLength': 500}}, 'required': ['level', 'reason']},
}, select_effort, safe=True, replay_safe=True, group='agents', agent_filter=lambda a: a.get('effort') == 'auto')
