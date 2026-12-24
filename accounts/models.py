import uuid

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.db import models


class UserRole(models.TextChoices):
    CUSTOMER = "customer", "Customer"
    RESTAURANT = "restaurant", "Restaurant"
    RIDER = "rider", "Rider"
    ADMIN = "admin", "Admin"


class UserManager(BaseUserManager):
    def create_user(
        self,
        email: str,
        password: str | None = None,
        name: str = "",
        role: str = UserRole.CUSTOMER,
        **extra_fields,
    ) -> "User":
        if not email:
            raise ValueError("Email address is required")
        email = self.normalize_email(email).lower()
        user = self.model(email=email, name=name or email.split("@")[0], role=role, **extra_fields)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user

    def create_superuser(self, email: str, password: str, name: str = "Admin", **extra_fields) -> "User":
        extra_fields["role"] = UserRole.ADMIN
        return self.create_user(email=email, password=password, name=name, **extra_fields)


class User(AbstractBaseUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True, max_length=255)
    name = models.CharField(max_length=150)
    role = models.CharField(max_length=20, choices=UserRole.choices, default=UserRole.CUSTOMER)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["name"]

    class Meta:
        db_table = "users"
        indexes = [models.Index(fields=["role"])]

    def __str__(self) -> str:
        return f"{self.email} ({self.role})"


class RestaurantProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="restaurant_profile")
    name = models.CharField(max_length=200)
    lat = models.FloatField()
    lng = models.FloatField()
    address = models.CharField(max_length=300, blank=True, default="")
    is_open = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "restaurants"
        indexes = [models.Index(fields=["lat", "lng"])]

    def __str__(self) -> str:
        return self.name


class RiderProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="rider_profile")
    name = models.CharField(max_length=150)
    capacity = models.PositiveIntegerField(default=2)
    active_order_count = models.PositiveIntegerField(default=0)
    last_lat = models.FloatField(null=True, blank=True)
    last_lng = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "riders"
        indexes = [models.Index(fields=["active_order_count", "capacity"])]

    def __str__(self) -> str:
        return f"{self.name} ({self.active_order_count}/{self.capacity})"
