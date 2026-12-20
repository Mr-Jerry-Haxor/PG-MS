from django.test import TestCase
from django.contrib.auth import get_user_model
from django.urls import reverse


class ProfileAdminPageTests(TestCase):
    def test_profile_changelist_renders(self):
        admin_user = get_user_model().objects.create_superuser(
            username="admin",
            email="admin@example.com",
            password="test-password",
        )
        self.client.force_login(admin_user)

        response = self.client.get(reverse("admin:accounts_profile_changelist"))

        self.assertEqual(response.status_code, 200)
