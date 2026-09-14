import type { Agent, WorkflowGraph, WorkflowNode, WorkflowTemplate } from './types'

export const WORKFLOW_TEMPLATES: WorkflowTemplate[] = [
  { id: 'linear', name: 'Agent pipeline', description: 'Each project agent works in turn and passes its result to the next.' },
  { id: 'research-report', name: 'Research → report', description: 'Research sources, synthesize findings, and check the final report.' },
  { id: 'content-review', name: 'Draft → review → publish', description: 'Draft and review content, then request approval before publishing.' },
  { id: 'fix-verify', name: 'Triage → fix → verify', description: 'Investigate a problem, implement a fix, and verify the result.' },
  { id: 'monitor-digest', name: 'Monitor → digest', description: 'Check for changes, prioritize findings, and prepare a digest.' },
  { id: 'data-analysis', name: 'Collect → analyze → report', description: 'Collect and validate data, analyze it, and explain the findings.' },
  { id: 'parallel-merge', name: 'Parallel research + merge', description: 'Research two perspectives in parallel, then combine the findings.' },
  { id: 'review-loop', name: 'Review with decision', description: 'Draft and review; approved work goes through an approval gate, otherwise revise.' },
  { id: 'blank', name: 'Blank canvas', description: 'Only Start and End. Add and connect agent steps yourself.' },
]

export function projectWorkflowAgents(agents: Agent[], projectId: number): Agent[] {
  return agents.filter(a => a.project_id === projectId)
}

export function workflowTemplateGraph(template: string, agents: Agent[]): WorkflowGraph {
  if (!WORKFLOW_TEMPLATES.some(t => t.id === template)) throw new Error('Choose a workflow template.')
  if (template !== 'blank' && !agents.length) throw new Error('Add an agent to this project before creating a pipeline.')
  const nodes: WorkflowNode[] = [{ id: 'start', type: 'start', title: 'Start' }]
  const edges: WorkflowGraph['edges'] = []
  const link = (from: string, to: string, label?: string) => edges.push({ id: `e${edges.length + 1}`, from, to, ...(label ? { label } : {}) })
  const step = (id: string, title: string, instructions: string, index: number) => {
    const agent = agents[index % agents.length]
    nodes.push({ id, type: 'step', title, instructions, agent_id: agent.id, agent_name: agent.name, on_fail: 'stop' })
  }
  if (template === 'parallel-merge') {
    step('research-a', 'Research primary sources', 'Research the workflow topic using primary sources. Cite evidence and identify uncertainty.', 0)
    step('research-b', 'Research alternatives', 'Independently research alternatives, counterarguments, and missing evidence for the workflow topic.', 1)
    nodes.push({ id: 'join', type: 'join', title: 'Combine research' })
    step('report', 'Synthesize report', 'Combine both research outputs into a sourced report; resolve disagreements and state limitations.', 2)
    link('start', 'research-a'); link('start', 'research-b'); link('research-a', 'join'); link('research-b', 'join'); link('join', 'report'); link('report', 'end')
  } else if (template === 'review-loop') {
    step('draft', 'Draft', 'Create a draft addressing the workflow name and description.', 0)
    step('review', 'Review', 'Review the draft for correctness and completeness. Clearly state whether it is ready to publish.', 1)
    nodes.push({ id: 'decision', type: 'branch', title: 'Ready to publish?', condition: 'Does the review explicitly say the draft is ready to publish?' }, { id: 'approval', type: 'gate', title: 'Approve publication' })
    step('publish', 'Publish approved work', 'Publish only the approved content to the destination specified in the workflow. If no destination is specified, return the final content and ask for one.', 0)
    step('revise', 'Revise for next review', 'Apply the review feedback and return the revised draft for review. Do not publish.', 0)
    link('start', 'draft'); link('draft', 'review'); link('review', 'decision'); link('decision', 'approval', 'yes'); link('decision', 'revise', 'no'); link('approval', 'publish'); link('publish', 'end'); link('revise', 'end')
  } else {
    const recipes: Record<string, [string, string][]> = {
      'linear': agents.map(a => [a.role || a.name, `Complete your part of this workflow using your role and the preceding results. Explain the result and hand off any remaining work.`]),
      'research-report': [['Research', 'Research the workflow topic and cite reliable sources.'], ['Write report', 'Synthesize the research into a clear report with sources and limitations.'], ['Check report', 'Check claims against the sources; correct errors and return the final report.']],
      'content-review': [['Draft content', 'Draft content for the audience and purpose in the workflow description.'], ['Review content', 'Review and improve the draft for accuracy, clarity, and completeness.'], ['Publish', 'Publish the approved content to the specified destination. If none is specified, return the final content and ask for a destination.']],
      'fix-verify': [['Triage', 'Reproduce the reported problem and identify its cause and acceptance criteria.'], ['Implement fix', 'Implement the smallest complete fix based on the triage findings.'], ['Verify', 'Verify the fix against the acceptance criteria and run relevant checks. Report evidence and unresolved defects.']],
      'monitor-digest': [['Check changes', 'Check the sources specified in the workflow for new or changed information. Record sources and dates.'], ['Prioritize', 'Deduplicate findings and rank changes by relevance and impact.'], ['Prepare digest', 'Prepare a concise digest with sources and suggested next actions.']],
      'data-analysis': [['Collect data', 'Collect the specified data and validate completeness, units, and provenance.'], ['Analyze', 'Analyze the data to answer the workflow question; state assumptions and uncertainty.'], ['Report findings', 'Explain the analysis, key findings, and limitations in a clear report.']],
      'blank': [],
    }
    let previous = 'start'
    for (const [index, [title, instructions]] of recipes[template].entries()) {
      if (template === 'content-review' && index === 2) {
        nodes.push({ id: 'approval', type: 'gate', title: 'Approve publication' }); link(previous, 'approval'); previous = 'approval'
      }
      const id = `step-${index + 1}`
      step(id, title, instructions, index); link(previous, id); previous = id
    }
    link(previous, 'end')
  }
  nodes.push({ id: 'end', type: 'end', title: 'Done' })
  return { nodes, edges }
}
