# Data Prism answer checker

Asks Data Prism the test questions, saves its answers, and scores each one against the
expected answer, with no manual comparison.

## Setup (once)
    pip install requests openpyxl

## 1. Score answers you already have (works today, no API needed)
Paste Data Prism's answers into `answers_template.csv` (columns `id`, `answer`), then:

    python prism_eval.py score --answers answers_template.csv --scenario batch1

`--scenario batch1` = only EN-01 and EN-02 approved · `--scenario all` = all 7 documents approved.

## 2. Confirm the API endpoints
Copy the token from DevTools > Network > any request > Request Headers > `Authorization`
(the long value after `Bearer`). Then:

    set PRISM_TOKEN=eyJhbGciOi...        (Windows)
    export PRISM_TOKEN=eyJhbGciOi...     (Mac/Linux)
    python prism_eval.py probe --chat-id 554be7ef-9998-4c69-8af0-b00139d0f001

This saves the raw API responses in `probe/` and prints the answer text it found.

## 3. Run everything automatically
    python prism_eval.py run --scenario batch1
    python prism_eval.py run --scenario all --only Q06,Q08     # just some questions

Each question is asked in a new chat titled `[AutoTest ...] Q08`, so they are easy to find
and delete. Output: an Excel report (Summary + Results) and `raw_answers_*.json`.

## How scoring works
Each expected answer is split into key facts (numbers, dates, names). Numbers and dates
are matched in any format, including Arabic: "31 March 2027", "31 Mar 2027", "2027-03-31"
and "٣١ مارس ٢٠٢٧" all match. Each question also lists wrong or outdated facts. Any hit on
those is a Fail. For example, 49.0% when the October report is approved is outdated, and a
"transformer" cause given before the minutes are uploaded is invented.

- Pass: all key facts present, nothing wrong
- Partial: some key facts present, nothing wrong
- Fail: a wrong or outdated fact, or no key facts
- Accuracy: key facts matched / key facts total (0% if anything wrong was found)

## Adding questions
Add an entry to `questions.json`. Token syntax:
`#53.3` number · `@2027-04-30` date · `re:<regex>` · `@NOTDOC` answer says it's not in the
documents · `a|b` either one.
