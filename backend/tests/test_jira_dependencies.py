import unittest

import support  # noqa: F401
from dependency_graph import (build_dependency_graph, extract_dependency_edges, find_cycles,
                              find_reverse_duplicates, validate_dependency_graph, would_create_cycle)
from jira_service import extract_adf_text, extract_issue_links, process_jira_issues


class DirectionNormalisation(unittest.TestCase):
    def test_blocks_means_linked_issue_depends_on_current(self):
        graph = build_dependency_graph(support.jira_issues())
        edges = {(e["dependent"], e["prerequisite"]) for e in graph["edges"]}
        self.assertEqual(edges, {("SDBP-2", "SDBP-3"), ("SDBP-2", "SDBP-4"), ("SDBP-4", "SDBP-5"),
                                 ("SDBP-6", "SDBP-5"), ("SDBP-6", "SDBP-7")})

    def test_link_seen_from_both_sides_is_one_edge(self):
        graph = build_dependency_graph(support.jira_issues())
        self.assertEqual(len(graph["edges"]), 5)
        self.assertTrue(graph["validation"]["is_valid"])

    def test_adf_description_text_is_extracted(self):
        issues = support.jira_issues()
        self.assertIn("Retrieve the customer's active policy", next(i for i in issues if i["issue_key"] == "SDBP-3")["description"])

    def test_inward_outward_labels_are_not_confused(self):
        links = extract_issue_links([{"type": support.BLOCKS, "inwardIssue": {"key": "A-1"}}])
        self.assertEqual((links[0]["direction"], links[0]["relationship"]), ("INWARD", "is blocked by"))

    def test_relates_to_and_epic_links_are_not_dependencies(self):
        relates = {"type": {"name": "Relates", "inward": "relates to", "outward": "relates to"},
                   "outwardIssue": {"key": "SDBP-5"}}
        issues = process_jira_issues(support.raw_jira_issues(extra_links=[("SDBP-3", relates)]))
        edges = extract_dependency_edges(issues)["edges"]
        self.assertEqual(len(edges), 5)

    def test_epic_is_never_an_endpoint(self):
        issues = support.jira_issues()
        issues[1]["issue_links"].append({"linked_issue_key": "SDBP-1", "link_type": "Blocks", "direction": "INWARD",
                                         "relationship": "is blocked by"})
        keys = {(e["dependent"], e["prerequisite"]) for e in extract_dependency_edges(issues)["edges"]}
        self.assertNotIn(("SDBP-2", "SDBP-1"), keys)

    def test_unexpected_combination_reported_as_invalid(self):
        issues = support.jira_issues()
        issues[1]["issue_links"].append({"linked_issue_key": "SDBP-3", "link_type": "Blocks", "direction": "OUTWARD",
                                         "relationship": "is blocked by"})
        self.assertTrue(extract_dependency_edges(issues)["invalid_links"])


class GraphValidation(unittest.TestCase):
    def edge(self, a, b):
        return {"dependent": a, "prerequisite": b}

    def test_cycle_detection(self):
        edges = [self.edge("A", "B"), self.edge("B", "C"), self.edge("C", "A")]
        self.assertTrue(find_cycles(edges))
        self.assertFalse(validate_dependency_graph(edges)["is_valid"])

    def test_duplicate_and_reverse_duplicate_detection(self):
        self.assertEqual(find_reverse_duplicates([self.edge("A", "B"), self.edge("B", "A")]), [("A", "B")])
        result = validate_dependency_graph([self.edge("A", "B"), self.edge("A", "B")])
        self.assertTrue(result["duplicate_edges"])

    def test_unknown_endpoint_detection(self):
        result = validate_dependency_graph([self.edge("A", "Z")], known_issue_keys={"A"})
        self.assertEqual(result["unknown_endpoints"], ["Z"])

    def test_would_create_cycle(self):
        edges = [self.edge("A", "B"), self.edge("B", "C")]
        self.assertTrue(would_create_cycle(edges, "C", "A"))
        self.assertFalse(would_create_cycle(edges, "A", "C"))


if __name__ == "__main__":
    unittest.main()
