# Copyright (c) 2026, Maker Murtaza and contributors
# For license information, please see license.txt

import json
from datetime import datetime

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import validate_email_address


class InstructorSession(Document):
	def validate(self):
		"""Calculate duration_hours and cost"""
		self.calculate_duration()
		self.calculate_cost()
		self.sync_batch_evaluator_role()

	def calculate_duration(self):
		"""Compute duration_hours from start_time and end_time"""
		if self.start_time and self.end_time:
			# Parse if they're strings
			if isinstance(self.start_time, str):
				start = datetime.fromisoformat(self.start_time)
			else:
				start = self.start_time

			if isinstance(self.end_time, str):
				end = datetime.fromisoformat(self.end_time)
			else:
				end = self.end_time

			delta = end - start
			self.duration_hours = round(delta.total_seconds() / 3600, 2)

	def calculate_cost(self):
		"""Compute cost = instructor.hourly_rate × duration_hours"""
		self.cost = 0
		if self.instructor and self.duration_hours:
			instructor_doc = frappe.get_doc("Instructor", self.instructor)
			self.cost = (instructor_doc.hourly_rate or 0) * self.duration_hours

	def sync_batch_evaluator_role(self):
		"""Grant the assigned instructor LMS's "Batch Evaluator" role when they're
		tied to a batch here, so LMS's own permission checks (LMS Batch,
		LMS Batch Enrollment) actually let them invite/enroll students.

		Written as a direct "Has Role" row rather than user_doc.add_roles(), same
		reasoning as Course Evaluator.validate_evaluator_role in the lms app: the
		session user (an Instructor, not necessarily able to save User docs) may
		not have write permission on User, so a normal role-grant save would be
		silently dropped.
		"""
		if not self.batch or not self.instructor:
			return

		user = frappe.db.get_value("Instructor", self.instructor, "user_link")
		if not user:
			return

		if frappe.db.exists("Has Role", {"parent": user, "role": "Batch Evaluator"}):
			return

		role = frappe.new_doc("Has Role")
		role.update(
			{
				"parent": user,
				"parenttype": "User",
				"parentfield": "roles",
				"role": "Batch Evaluator",
			}
		)
		role.insert(ignore_permissions=True)
		frappe.clear_cache(user=user)

	def on_trash(self):
		self.revoke_batch_evaluator_role()

	def revoke_batch_evaluator_role(self):
		"""Revoke Batch Evaluator only if this was the last Instructor Session
		tying this instructor to any batch -- an instructor with other sessions
		still needs the role."""
		if not self.batch or not self.instructor:
			return

		user = frappe.db.get_value("Instructor", self.instructor, "user_link")
		if not user:
			return

		other_sessions = frappe.db.exists(
			"Instructor Session",
			{
				"instructor": self.instructor,
				"batch": ["is", "set"],
				"name": ["!=", self.name],
			},
		)
		if other_sessions:
			return

		frappe.db.delete("Has Role", {"parent": user, "role": "Batch Evaluator"})
		frappe.clear_cache(user=user)


def _get_session_instructor_user(instructor_session):
	return frappe.db.get_value("Instructor", instructor_session.instructor, "user_link")


def _check_can_invite(instructor_session):
	"""Only the instructor assigned to this session, a Moderator, or a System
	Manager may invite students through it."""
	session_user = frappe.session.user
	roles = frappe.get_roles(session_user)
	if "System Manager" in roles or "Moderator" in roles:
		return

	assigned_user = _get_session_instructor_user(instructor_session)
	if assigned_user and assigned_user == session_user:
		return

	frappe.throw(
		_("You are not the instructor assigned to this session."), frappe.PermissionError
	)


@frappe.whitelist()
def invite_students(instructor_session: str, students):
	"""Invite a batch of students to the LMS Batch linked to this Instructor
	Session: create (or reuse) a User for each email, then enroll them in the
	batch. Enrollment triggers LMS's own confirmation email
	(LMSBatchEnrollment.after_insert -> send_confirmation_email).

	`students` is a JSON-encoded list of {"email": ..., "full_name": ...}
	(full_name optional).
	"""
	if isinstance(students, str):
		students = json.loads(students)
	if not students:
		frappe.throw(_("No students provided."))

	session = frappe.get_doc("Instructor Session", instructor_session)
	_check_can_invite(session)

	if not session.batch:
		frappe.throw(_("This Instructor Session is not linked to a Batch."))

	results = {"invited": [], "already_enrolled": [], "errors": []}

	for student in students:
		email = (student.get("email") or "").strip().lower()
		full_name = student.get("full_name") or ""

		if not email:
			results["errors"].append({"email": email, "error": _("Missing email.")})
			continue

		try:
			validate_email_address(email, throw=True)
		except frappe.InvalidEmailAddressError:
			results["errors"].append({"email": email, "error": _("Invalid email address.")})
			continue

		if frappe.db.exists(
			"LMS Batch Enrollment", {"batch": session.batch, "member": email}
		):
			results["already_enrolled"].append(email)
			continue

		try:
			# Scoped bypass: the instructor was already authorized above to invite
			# into this specific batch; that authorization is the boundary, not
			# per-doctype create permission on User / LMS Batch Enrollment (the
			# instructor typically holds neither).
			user = _get_or_create_student_user(email, full_name)
			enrollment = frappe.new_doc("LMS Batch Enrollment")
			enrollment.batch = session.batch
			enrollment.member = user.name
			enrollment.insert(ignore_permissions=True)
			results["invited"].append(email)
		except Exception as e:
			frappe.log_error(title="Instructor batch invite failed", message=frappe.get_traceback())
			results["errors"].append({"email": email, "error": str(e)})

	return results


def _get_or_create_student_user(email, full_name=""):
	if frappe.db.exists("User", email):
		return frappe.get_doc("User", email)

	name_parts = full_name.split() if full_name else []
	first_name = name_parts[0] if name_parts else email.split("@")[0]
	last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else ""

	user = frappe.new_doc("User")
	user.email = email
	user.first_name = first_name
	user.last_name = last_name
	user.full_name = full_name or first_name
	user.send_welcome_email = True
	user.append("roles", {"role": "LMS Student"})
	user.insert(ignore_permissions=True)
	return user
