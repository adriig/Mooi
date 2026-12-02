package dev.mooi.mic.features;

import dev.mooi.mic.features.ProjectWorkFeature.*;
import org.junit.jupiter.api.Test;

import java.time.Clock;
import java.util.List;
import java.util.Optional;
import java.util.UUID;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.Mockito.*;

class ProjectDefinitionProposalTest {
    private final UUID owner = UUID.randomUUID();
    private final UUID project = UUID.randomUUID();
    private final WorkProjectRepository projects = mock(WorkProjectRepository.class);
    private final ProjectDefinitionRepository definitions = mock(ProjectDefinitionRepository.class);
    private final ProjectProposalRepository proposals = mock(ProjectProposalRepository.class);
    private final RoadmapEntryRepository roadmap = mock(RoadmapEntryRepository.class);
    private final WorkItemRepository items = mock(WorkItemRepository.class);
    private final ProjectDefinitionService service = new ProjectDefinitionService(
            mock(WorkService.class), items, projects, definitions, proposals, roadmap);

    @Test
    void firstProposalIsPersistedOnceAndIdenticalRetryReturnsItWithoutWork() {
        UUID proposalId = UUID.randomUUID();
        ProjectProposal proposal = new ProjectProposal(proposalId, null, "Vision", "Architecture",
                List.of(new ProjectDecision("No tests", "Small team", "All tasks")), List.of(),
                new FeatureDraft("Foundations", "Base", null, List.of(
                        new TaskDraft("docs", "Write docs", TaskCategory.docs, "Write design documents", "Docs exist",
                                null, List.of(), true, false, null, List.of()))));
        WorkProject projectRow = new WorkProject();
        when(projects.findLockedByIdAndPlayerId(project, owner)).thenReturn(Optional.of(projectRow));
        when(definitions.findByProjectId(project)).thenReturn(Optional.empty());
        when(definitions.saveAndFlush(any(ProjectDefinition.class))).thenAnswer(call -> {
            ProjectDefinition saved = call.getArgument(0);
            when(definitions.findByProjectId(project)).thenReturn(Optional.of(saved));
            return saved;
        });
        when(proposals.findByDefinitionIdAndProposalId(any(), eq(proposalId))).thenReturn(Optional.empty());
        when(roadmap.findByDefinitionIdOrderByPositionAsc(any())).thenReturn(List.of());

        ProjectDefinitionResult first = service.propose(owner, project, proposal);

        assertEquals(proposal, first.definition().proposal());
        assertTrue(first.items().isEmpty());
        var revision = org.mockito.ArgumentCaptor.forClass(ProjectProposalRow.class);
        verify(proposals).save(revision.capture());
        assertEquals(proposalId, revision.getValue().getProposalId());

        when(proposals.findByDefinitionIdAndProposalId(any(), eq(proposalId)))
                .thenReturn(Optional.of(revision.getValue()));
        ProjectDefinitionResult retry = service.propose(owner, project, proposal);

        assertEquals(first.definition(), retry.definition());
        assertTrue(retry.items().isEmpty());
        verify(proposals, times(1)).save(any(ProjectProposalRow.class));
        verify(items, never()).save(any());
    }

    @Test
    void rejectsWrongPreviousProposalAndInvalidRoadmapBeforePersisting() {
        when(projects.findLockedByIdAndPlayerId(project, owner)).thenReturn(Optional.of(new WorkProject()));
        when(definitions.findByProjectId(project)).thenReturn(Optional.empty());
        ProjectProposal badPrevious = proposal(UUID.randomUUID(), UUID.randomUUID(), List.of());
        assertThrows(org.springframework.web.server.ResponseStatusException.class,
                () -> service.propose(owner, project, badPrevious));

        ProjectProposal badRoadmap = proposal(UUID.randomUUID(), null, List.of(
                new RoadmapEntryDraft("later", "Later", "Goal", List.of("missing"))));
        assertThrows(org.springframework.web.server.ResponseStatusException.class,
                () -> service.propose(owner, project, badRoadmap));
        verify(definitions, never()).saveAndFlush(any());
        verify(proposals, never()).save(any());
    }

    private ProjectProposal proposal(UUID id, UUID previous, List<RoadmapEntryDraft> entries) {
        return new ProjectProposal(id, previous, "Vision", "Architecture", List.of(), entries,
                new FeatureDraft("Foundations", "Base", null, List.of(
                        new TaskDraft("docs", "Write docs", TaskCategory.docs, "Write design documents", "Docs exist",
                                null, List.of(), true, false, null, List.of()))));
    }
}
