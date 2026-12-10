# Project Bank workbook findings

## Source and inspection

- Source: `Project Bank format.xlsx`, supplied by the client.
- Preserved copy: this folder contains the original file unchanged.
- SHA-256: `242e2948b0073ae4b165f42438961b730a5cf3f8dda234c41bd805fa0bba452e`.
- Inspection date: 9 December 2026.
- The workbook was read as an XLSX ZIP/XML package. No formulas were recalculated and no workbook content was executed.

## What the workbook contains

The workbook has one visible sheet, `New Format`, titled `PROJECT DATA COLLECTION`. It is a blank project-bank template, not a data export: there are no completed project records, formulas, validation lists, comments, macros, charts, tables, or external links.

The sheet contains three blank project blocks. Each block is four lines high and labels the detail groups:

1. Company Details
2. Consultant Details
3. Contractor Details
4. Project Details

The repeated blocks are numbered 1.0, 2.0 and 3.0. The merged cells and print setup are presentation choices for manual entry; they are not evidence that the application should store exactly four fixed rows per project.

## Exact columns in the template

| Column | Client heading | Meaning to preserve | Implementation caution |
| --- | --- | --- | --- |
| A | S.N. | Display sequence | Generate in the view/export; do not use as the permanent project ID. |
| B | Date | A project-bank date | Clarify whether this means created date, last updated date, expected start, or another business date. |
| C | Particulars | Detail group label | In the application this is better represented by related role records/sections than repeated spreadsheet rows. |
| D | Name | Person/company name | The workbook does not distinguish the entity type; link to customer/contact/company where known. |
| E | Address | Address | Separate project/site address from a person's or company's mailing address if both are needed. |
| F | Contact Person | Contact name | A project may have multiple contacts; do not restrict it to one field without confirmation. |
| G | Contact No. | Contact phone | Normalize and link to the relevant contact/customer; do not make this a second customer identity. |
| H | E-Mail Address (If any) | Optional email | Validate when supplied; optionality is explicit in the source. |
| I | Project Phase | Current project/opportunity phase | Use the configurable project-stage model; the workbook provides no phase values. |
| J | Expected Area (Qty) | Expected quantity/area | Store numeric value and unit separately. The source does not define units or whether multiple quantities are allowed. |
| K | Intrested Materials/ Brand | Interested materials/brands | Preserve the business concept, correct the spelling in UI, and model repeatable product/category interests if reporting is required. |
| L | Total Expected Value | Estimated project/opportunity value | Keep separate from recorded sales. Confirm currency and whether this is a total project estimate or expected showroom value. |
| M | Remarks | Free-text notes | Keep as notes, not as a substitute for structured status, dates, or relationships. |

## Product implications

The workbook supports a Project Bank / project-opportunity module connected to the existing customer and inquiry workflow. It does not justify a separate mandatory customer record for every company, consultant, or contractor. A safer first model is:

- one project linked to an existing customer or organization when known;
- repeatable project contacts with a role such as company, consultant, contractor, or other;
- a project/site address distinct from contact addresses;
- a configurable phase/stage and stage history;
- repeatable material/category interests;
- quantity plus unit, estimated value plus currency, and explicit dates;
- remarks and activity history;
- optional link from inquiry to project and from project to recorded sales.

This keeps the project bank useful for a home-essentials showroom (tiles, marble, washroom products, toilets and decoration) without turning the spreadsheet into an inventory or accounting module. Recorded sales remain the source of truth for conversion, as already decided; `Total Expected Value` is only an estimate.

## What is not evidenced by the workbook

The template does not define project IDs, customer/mobile linkage, project type, status values, phase catalog, site location rules, assigned employee, expected completion date, quantity units, currency, product taxonomy, multiple-contact rules, inquiry relationships, sales/invoice references, permissions, audit history, import/export behavior, or whether the client wants data entry versus a report format.

These must not be invented from the blank layout. The existing requirements remain the working baseline; this workbook is additional client evidence for the project module.

## Decisions to obtain before implementation

1. What do Company, Consultant, Contractor and Project Details mean in the client's operating process, and can each project have multiple people/companies in each role?
2. Which date is represented by `Date`? Which date(s) are needed for project creation, expected start and expected completion?
3. Which units apply to `Expected Area (Qty)` (for example square feet, square metres, pieces), and can one project contain multiple quantities?
4. Is expected value in NPR, and does it represent the whole construction project, the showroom opportunity, or an expected order value?
5. What project phases should be seeded, and can administrators customize them?
6. Which existing customer/inquiry should own a project, and can a customer have multiple projects?
7. Is this template only a reference/report export, or must users import and enter projects using this layout?

The open-decision log records these questions as DEC-29 through DEC-36. No application code was changed while reviewing the workbook.

