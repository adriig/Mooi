import { describe, expect, test } from 'bun:test';
import type { IssueDefinition, IssueDefinitionProposal } from '../src/features/work/api/workApi';
import { canAcceptProposal, isProposalComplete } from '../src/features/work/lib/proposalValidity';

const proposal = (overrides: Partial<IssueDefinitionProposal> = {}): IssueDefinitionProposal => ({
  proposalId: 'p1', previousProposalId: null, title: 'Title', description: 'Description', valid: true,
  acceptance: 'Criteria', kind: 'defect', category: 'dev', breakdown: null, feature: null, ...overrides,
});
const definition = (overrides: Partial<IssueDefinition> = {}): IssueDefinition => ({
  state: 'NEW', proposal: proposal(), accepted: null, issueNumbers: [], featureId: null, ...overrides,
});
const part = { title: 'a', description: 'b', acceptance: 'c', kind: 'defect' as const, category: 'dev' as const };

describe('proposal contract shared by the item dialog and the review dialog', () => {
  test('a complete proposal can be accepted', () => expect(canAcceptProposal(definition())).toBe(true));

  test.each([
    proposal({ title: ' ' }),
    proposal({ description: '' }),
    proposal({ acceptance: ' ' }),
    proposal({ breakdown: [{ ...part, acceptance: '' }] }),
    proposal({ feature: { title: 'f', spec: '' } }),
    proposal({ feature: { title: 'f', spec: 's', tasks: [{ title: 't', description: '', acceptance: 'x' }] } }),
  ])('rejects incomplete proposals: %o', (candidate) => {
    expect(isProposalComplete(candidate)).toBe(false);
    expect(canAcceptProposal(definition({ proposal: candidate }))).toBe(false);
  });

  test('an invalid report needs no description or criteria', () => {
    expect(isProposalComplete(proposal({ valid: false, description: '', acceptance: '' }))).toBe(true);
  });

  test('only a NEW issue with a not yet accepted proposal accepts', () => {
    expect(canAcceptProposal(null)).toBe(false);
    expect(canAcceptProposal(definition({ proposal: null }))).toBe(false);
    expect(canAcceptProposal(definition({ state: 'DEFINED' }))).toBe(false);
    expect(canAcceptProposal(definition({ accepted: proposal() }))).toBe(false);
  });
});
