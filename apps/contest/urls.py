from django.urls import path

from . import views

app_name = "contest"

urlpatterns = [
    path("", views.problem_list, name="problem_list"),
    path("problem/<int:pk>/", views.problem_detail, name="problem_detail"),
    path("problem/<int:pk>/submit/", views.submit, name="submit"),
    path("my/", views.my_submissions, name="my_submissions"),
    path("file/<int:pk>/", views.submission_file, name="submission_file"),
    # Проверка решений и выгрузка ведомости.
    path("review/save-grade/", views.review_save_grade, name="review_save_grade"),
    path("review/save-comment/", views.review_save_comment, name="review_save_comment"),
    path("review/<int:pk>/", views.review_detail, name="review_detail"),
    path("export-grading/", views.online_grading_export, name="export_grading"),
    # Редактирование задачи и удаление вложений.
    path("problems/<int:pk>/edit/", views.problem_edit, name="problem_edit"),
    path(
        "problems/<int:problem_pk>/attachments/<int:attachment_pk>/delete/",
        views.problem_attachment_delete,
        name="problem_attachment_delete",
    ),
]
