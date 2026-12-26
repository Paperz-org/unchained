from django.db import models


class Review(models.Model):
    text = models.TextField()
    stars = models.PositiveSmallIntegerField(choices=[(stars, "*" * stars) for stars in range(1, 6)])
