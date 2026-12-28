import uuid

from django.core.exceptions import ValidationError
from django.db import models


class Author(models.Model):
    name = models.CharField(max_length=20)


class Tag(models.Model):
    name = models.CharField(max_length=20)


class Book(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=20, unique=True)
    author = models.ForeignKey(Author, on_delete=models.PROTECT)
    tags = models.ManyToManyField(Tag, blank=True)
    in_print = models.BooleanField(default=True)
    extra = models.JSONField(default=dict, blank=True)
    secret = models.CharField(max_length=20, default="hidden")
    added = models.DateTimeField(auto_now_add=True)

    def clean(self) -> None:
        if self.title == "forbidden":
            raise ValidationError("Not this one")


class Scan(models.Model):
    image = models.FileField()
    label = models.CharField(max_length=20)
