# Showroom CRM project requirements

Working requirements baseline, prepared on 8 December 2026 from the supplied showroom notes and the decisions already made in this conversation. This is a documentation and planning step; it does not authorize implementing every proposed feature at once.

The product follows customers from first contact through inquiries, follow-ups, projects and purchases, with employee accountability and SMS communication. Accounting and stock remain in the client's existing software.

| Document | Read it for |
| --- | --- |
| [Linked employee reports](LINKED_EMPLOYEE_REPORTS.md) | Automatic task/visit/CRM links, report summaries, source snapshots, correction history and scoped exports |
| [Custom forms](CUSTOM_FORMS.md) | Configurable field types/layouts, published versions, submissions, report fields/filters/sorting and exports |
| [Employee performance reports](EMPLOYEE_PERFORMANCE.md) | Employee comparison, unique totals, metric definitions, previous periods, drill-down and exports |
| [Change 13 deployment check](DEPLOYMENT_CHECK_13.md) | Persistent notification inbox, workflow alerts, WebSocket delivery and browser Web Push |
| [Project requirements](PROJECT_REQUIREMENTS.md) | Module requirements, fields, workflows, business rules, reports, UI boundaries and acceptance criteria |
| [Open decisions](OPEN_DECISIONS.md) | Questions that need business answers, scope ambiguities and suggested starting positions |
| [Current state and implementation plan](IMPLEMENTATION_PLAN.md) | What exists in this repository, what is still a prototype, dependencies and the proposed order of work |
| [Change 1 deployment check](DEPLOYMENT_CHECK_01.md) | Deploy and verify shared customer discovery across branches |
| [Change 2 deployment check](DEPLOYMENT_CHECK_02.md) | Deploy and verify inquiry registration, assignments and initial interaction history |
| [Change 3 deployment check](DEPLOYMENT_CHECK_03.md) | Deploy and verify scheduled follow-ups, overdue work and outcome-required completion |
| [Change 4 deployment check](DEPLOYMENT_CHECK_04.md) | Deploy and verify follow-up rescheduling, cancellation and schedule history |
| [Change 5 deployment check](DEPLOYMENT_CHECK_05.md) | Deploy and verify inquiry stages, loss reasons, reopening and stage history |
| [Change 6 deployment check](DEPLOYMENT_CHECK_06.md) | Deploy and verify customer/inquiry sales, persistent purchase history and sale-backed conversion |
| [Change 7 deployment check](DEPLOYMENT_CHECK_07.md) | Deploy and verify later customer interactions and searchable activity history |
| [Change 8 deployment check](DEPLOYMENT_CHECK_08.md) | Deploy and verify live CRM counts, conversion definitions and outstanding work |
| [Change 12 deployment check](DEPLOYMENT_CHECK_12.md) | Complete bulk audiences, queue controls, provider batching and supervised scheduling |
| [Change 11 deployment check](DEPLOYMENT_CHECK_11.md) | Multiple inquiry/sale employees and a shared custom product/category catalog |
| [Change 10 deployment check](DEPLOYMENT_CHECK_10.md) | Work/site visits, project-issue reassignment, protected attachments and persistent SMS events/scheduling |
| [Change 9 deployment check](DEPLOYMENT_CHECK_09.md) | Deploy and verify the first Project Bank/project workflow slice |
| [Original supplied notes](source-notes.txt) | Preserved input, including original wording and illustrative examples |
| [Project Bank workbook findings](references/project-bank/PROJECT_BANK_FINDINGS.md) | Client workbook inspection, exact fields, structure, implications and unresolved decisions |
| [Customer journey and reporting design](CUSTOMER_JOURNEY_AND_REPORTING.md) | Customer problems, activity boundaries and reporting rules for the extensible CRM |

## How to use these documents

1. Review the product boundary and open decisions before modifying the application.
2. Choose one module or workflow from the implementation plan.
3. Resolve that workflow's blocking questions and record the answers in the decision log.
4. Implement its UI, backend, permissions, validation and tests together.
5. Verify its acceptance criteria before moving to the next module.

Requirement IDs are stable references for later tasks. A requirement marked **Baseline** is a working target extracted from the notes, not a claim that it is already implemented. **Established** identifies a decision already made in this conversation. **Proposed** identifies a recommendation or illustrative design from the notes. **Open** identifies a missing or conflicting business decision.

Examples, dashboard sample figures and external image links in the supplied notes are not production data or approved UI designs. The original seven-purpose SMS brief is referenced in those notes but was not supplied here; its unspecified purposes are not reconstructed.

Current API and deployment details remain in [the workspace API guide](../../WORKSPACE_API.md), [SMS settings](../../SMS_SETTINGS.md), and [deployment documentation](../../deploy/DEPLOYMENT.md). These requirements describe the intended product; those guides describe existing behavior.
