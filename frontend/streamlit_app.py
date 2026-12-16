"""Streamlit interface for the real requirement change impact backend."""

import json
import sys
import tempfile
from pathlib import Path

import streamlit as st

# Locate the existing backend without moving or copying its files.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"

sys.path.insert(0, str(BACKEND_DIR))

from analysis_pipeline import run_analysis_pipeline


st.set_page_config(
    page_title="Requirement Impact Analyzer",
    page_icon="🔎",
    layout="wide",
)

st.title("🔎 AI-Assisted Requirement Change Impact Analyzer")
st.caption("Powered by your existing Jira + Ollama backend")

st.info(
    "Upload a revised business requirements document. "
    "The backend will extract requirements, retrieve Jira issues, "
    "and analyze potential impacts. This analysis is read-only: "
    "it does not modify Jira."
)

uploaded_file = st.file_uploader(
    "Upload requirements document",
    type=["pdf", "docx"],
    help="Supported formats: PDF and DOCX.",
)

if "analysis_result" not in st.session_state:
    st.session_state.analysis_result = None

if "analysis_error" not in st.session_state:
    st.session_state.analysis_error = None

analyze_button = st.button(
    "Run requirement impact analysis",
    type="primary",
    disabled=uploaded_file is None,
)

if analyze_button and uploaded_file is not None:
    temporary_path = None
    st.session_state.analysis_result = None
    st.session_state.analysis_error = None

    try:
        # Save the uploaded document temporarily for the backend.
        BACKEND_DIR.joinpath("data", "raw").mkdir(
            parents=True, exist_ok=True
        )

        suffix = Path(uploaded_file.name).suffix.lower()

        with tempfile.NamedTemporaryFile(
            mode="wb",
            suffix=suffix,
            prefix="streamlit_upload_",
            dir=BACKEND_DIR / "data" / "raw",
            delete=False,
        ) as temporary_file:
            temporary_file.write(uploaded_file.getbuffer())
            temporary_path = Path(temporary_file.name)

        progress_bar = st.progress(0, text="Preparing analysis...")
        progress_message = st.empty()

        def update_progress(event):
            percent = int(event.get("percent", 0))
            message = event.get("message", "Analysis is running...")
            progress_bar.progress(
                max(0, min(100, percent)),
                text=f"{percent}% — {message}"
            )

            completed = event.get("completed")
            total = event.get("total")
            if completed is not None and total is not None:
                progress_message.caption(
                    f"Story assessments completed: {completed} of {total}"
                )
            else:
                progress_message.caption(message)

        result = run_analysis_pipeline(
            str(temporary_path),
            progress_callback=update_progress
        )

        st.session_state.analysis_result = result

    except Exception as exc:
        st.session_state.analysis_error = (
            f"{type(exc).__name__}: {exc}"
        )

    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()


# Display any execution error.
if st.session_state.analysis_error:
    st.error("The analysis could not be started or completed.")
    st.code(st.session_state.analysis_error)


# Display the results returned by the real backend.
result = st.session_state.analysis_result

if result:
    st.divider()
    st.header("Analysis Report")

    status = result.get("status", "UNKNOWN")

    if status == "ANALYSIS_FAILED":
        st.error("Analysis failed. See the failure details below.")
    elif status == "VALIDATION_FAILED":
        st.warning("Analysis completed, but validation reported failures.")
    else:
        st.success(f"Analysis status: {status}")

    summary = result.get("summary", {})

    col1, col2, col3, col4 = st.columns(4)

    col1.metric(
        "Jira issues analyzed",
        result.get("jira_issues_analyzed", 0),
    )

    col2.metric(
        "Requirements extracted",
        len(result.get("requirements", [])),
    )

    col3.metric(
        "Story impacts assessed",
        len(result.get("change_analysis", {}).get("impacts", [])),
    )

    col4.metric(
        "Open review items",
        summary.get("open_review_items", 0),
    )

    st.write("**Source document:**", result.get(
        "source_document", {}
    ).get("filename", "Unknown"))

    st.write("**Approval status:**", result.get(
        "approval_status", "Unknown"
    ))

    st.write(
        "**Jira write performed:**",
        result.get("jira_write_performed", False),
    )

    # Story impact classifications.
    st.subheader("1. Story Impact Analysis")

    change_analysis = result.get("change_analysis", {})
    impacts = change_analysis.get("impacts", [])

    if impacts:
        rows = []

        for impact in impacts:
            row = {}

            for key, value in impact.items():
                if key == "assessments":
                    continue

                if isinstance(value, (dict, list)):
                    row[key] = json.dumps(value, ensure_ascii=False)
                else:
                    row[key] = value

            rows.append(row)

        st.dataframe(rows, use_container_width=True, hide_index=True)
    else:
        st.info("No story impact records are available.")

    # Classification groups.
    st.subheader("2. Impact Classification Groups")

    buckets = [
        "direct_impacts",
        "indirect_impacts",
        "dependency_only_impacts",
        "no_change_impacts",
        "uncertain_impacts",
        "unaffected_impacts",
    ]

    for bucket in buckets:
        items = change_analysis.get(bucket, [])

        if items:
            with st.expander(
                f"{bucket.replace('_', ' ').title()} ({len(items)})"
            ):
                st.write(items)

    # Dependency analysis.
    st.subheader("3. Dependency Analysis")

    dependency_analysis = result.get("dependency_analysis", {})

    if dependency_analysis:
        st.json(dependency_analysis)
    else:
        st.info("No dependency analysis is available.")

    # Missing stories.
    st.subheader("4. Missing Story Analysis")

    missing_stories = result.get("missing_stories", [])

    if missing_stories:
        st.json(missing_stories)
    else:
        st.info("No missing-story records are available.")

    # Proposed stories.
    st.subheader("5. Proposed Stories")

    proposals = result.get("story_proposals", {})

    if proposals:
        st.json(proposals)
    else:
        st.info("No story proposals are available.")

    # Validation.
    st.subheader("6. Validation and Review")

    validation = result.get("validation", {})

    if validation:
        st.write(
            "**Validation status:**",
            validation.get("status", "Unknown"),
        )

        if validation.get("errors"):
            st.error("Validation errors")
            st.write(validation["errors"])

        if validation.get("warnings"):
            st.warning("Validation warnings")
            st.write(validation["warnings"])

        if validation.get("review_items"):
            st.write("Items requiring human review:")
            st.json(validation["review_items"])

    # Complete JSON report.
    st.subheader("7. Complete Analysis Result")

    json_data = json.dumps(
        result,
        indent=2,
        ensure_ascii=False,
        default=str,
    )

    st.download_button(
        label="Download complete analysis report (JSON)",
        data=json_data,
        file_name="requirement_impact_analysis.json",
        mime="application/json",
    )

    with st.expander("View complete JSON report"):
        st.json(result)

    st.caption(
        "Impact findings and proposed stories are recommendations for "
        "human review, not automatic approvals or Jira changes."
    )
