"""Check and rebuild the Employee tree (lft / rgt).

The tree columns lft and rgt are an index ERPNext computes from reports_to.
When they go wrong, changing an employee's reports_to fails with
"Item cannot be added to its own descendents" (e.g. during mobile check-in).

Read-only check:
    bench --site <site> execute employee_self_service.employee_self_service.utils.rebuild_employee_tree.check

Rebuild (writes only lft and rgt; reports_to and every other field are only read):
    bench --site <site> execute employee_self_service.employee_self_service.utils.rebuild_employee_tree.run

Take a backup first and run it outside check-in hours.
"""

import frappe
from frappe.utils.nestedset import rebuild_tree


def _health():
	"""Counts that are all 0 in a healthy tree."""
	outside_parent = frappe.db.sql("""
		SELECT COUNT(*) FROM `tabEmployee` c
		JOIN `tabEmployee` p ON p.name = c.reports_to
		WHERE c.lft <= p.lft OR c.rgt >= p.rgt
	""")[0][0]
	duplicate_lft = frappe.db.sql("""
		SELECT COUNT(*) FROM (
			SELECT lft FROM `tabEmployee` GROUP BY lft HAVING COUNT(*) > 1
		) x
	""")[0][0]
	duplicate_rgt = frappe.db.sql("""
		SELECT COUNT(*) FROM (
			SELECT rgt FROM `tabEmployee` GROUP BY rgt HAVING COUNT(*) > 1
		) x
	""")[0][0]
	return {
		"employees_outside_manager_range": outside_parent,
		"duplicate_lft_values": duplicate_lft,
		"duplicate_rgt_values": duplicate_rgt,
	}


def _reports_to_problems():
	"""reports_to loops or missing managers would break the rebuild."""
	parent = dict(frappe.db.sql("SELECT name, IFNULL(reports_to, '') FROM `tabEmployee`"))
	missing = sorted(name for name, p in parent.items() if p and p not in parent)
	loops = set()
	for start in parent:
		seen, node = [], start
		while node and node in parent and node not in seen:
			seen.append(node)
			node = parent[node]
		if node and node in seen:
			loops.add(tuple(sorted(seen[seen.index(node):])))
	return missing, sorted(loops)


def check():
	"""Read-only: print the tree health. Changes nothing."""
	health = _health()
	missing, loops = _reports_to_problems()
	print("Employee tree health:", health)
	print("Employees whose reports_to does not exist:", missing or "none")
	print("reports_to loops:", loops or "none")
	return health


def run():
	"""Rebuild lft / rgt for every Employee from reports_to, then commit."""
	missing, loops = _reports_to_problems()
	if missing or loops:
		print("Not rebuilding: fix these reports_to values first.")
		print("Employees whose reports_to does not exist:", missing or "none")
		print("reports_to loops:", loops or "none")
		return

	print("Before:", _health())
	rebuild_tree("Employee", "reports_to")
	frappe.db.commit()
	after = _health()
	print("After: ", after)
	if any(after.values()):
		print("WARNING: tree still not healthy, check the counts above.")
	else:
		print("Employee tree rebuilt successfully.")
	return after
