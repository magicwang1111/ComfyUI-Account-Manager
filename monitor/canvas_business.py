"""Browser-to-worker boundary. Rebuild the API graph, never relay browser metadata."""
import json
import math
import re

from deploy.business_nodes import CPU, GATEWAY


class GatewayRequired(ValueError):
    """This graph needs a provider outside the enabled set."""


# Reviewed required/optional names only from the 114 registry. No defaults or hidden inputs.
FIELDS = {
    'Audio Cut (mtb)': 'audio length offset'.split(),
    'BatchImagesNode': 'images'.split(),
    'CR Text': 'text'.split(),
    'ComfyUI-GPT-image Edit': 'prompt images model n size aspect_ratio quality background output_format input_fidelity model_override'.split(),
    'ComfyUI-LLM Agent SDK': 'prompt agent_model skill_override image_model thinking_level output_dir max_agent_turns publish_to_oss reference_images images mask input_path'.split(),
    'ComfyUI-LLM Agent Task': 'prompt agent_model skill_override image_model thinking_level output_dir max_agent_turns publish_to_oss reference_images images mask input_path'.split(),
    'ComfyUI-LLM Bailian ASR': 'video language timestamps diarization'.split(),
    'ComfyUI-LLM Claude': 'model thinking_level system_prompt user_prompt image'.split(),
    'ComfyUI-LLM Concat Video Files': 'video_1 video_2 filename_prefix'.split(),
    'ComfyUI-LLM DeepSeek': 'model thinking_level system_prompt user_prompt'.split(),
    'ComfyUI-LLM GPT': 'model thinking_level system_prompt user_prompt image'.split(),
    'ComfyUI-LLM Gemini': 'model thinking_level system_prompt user_prompt image video original_mp4'.split(),
    'ComfyUI-LLM Gemini 4 Agent': 'prompt agent_model skill_override image_model thinking_level output_dir max_agent_turns publish_to_oss reference_images images mask input_path videos original_mp4s audios'.split(),
    'ComfyUI-LLM Qwen': 'model system_prompt user_prompt image'.split(),
    'ComfyUI-LLM Qwen Agent': 'prompt agent_model skill_override image_model thinking_level output_dir max_agent_turns publish_to_oss video_fps reference_images images mask input_path video original_mp4 audio'.split(),
    'ComfyUI-LLM Qwen Bailian': 'model thinking_level system_prompt user_prompt image video'.split(),
    'ComfyUI-LLM Skill Prompt': 'skill include_references'.split(),
    'ComfyUI-LLM Split Segments': 'text'.split(),
    'ComfyUI-LLM Timestamp Concat': 'video_1 video_2'.split(),
    'ComfyUI-LLM Video Info': 'video'.split(),
    'ComfyUI-LLM Video Output': 'video'.split(),
    'ComfyUI-Nanobanana Nano Banana 2': 'prompt seed aspect_ratio response_mode images system_prompt parallel_requests resolution thinking_level include_thoughts'.split(),
    'ComfyUI-Nanobanana Nano Banana 2.1': 'prompt seed aspect_ratio response_mode images system_prompt parallel_requests resolution thinking_level include_thoughts'.split(),
    'ComfyUI-Nanobanana Nano Banana 3 Advanced': 'task prompt resolution aspect_ratio background thinking_level seed strict_mask preserve_input_alpha layer_count search images mask conversation references'.split(),
    'ComfyUI-Nanobanana Nano Banana 3 Save Image': 'images'.split(),
    'ComfyUI-Nanobanana Nano Banana 3 Save SVG': 'svg'.split(),
    'ComfyUI-Nanobanana Nano Banana Pro': 'prompt seed aspect_ratio response_mode images system_prompt parallel_requests resolution thinking_level'.split(),
    'ComfyUI-Nanobanana Save Image': 'images'.split(),
    'ComfyUI-Seedance 2.5 Omni-to-Video': 'model omni_reference_task_type prompt resolution duration ratio generate_audio watermark output_format draft'.split(),
    'ComfyUI-Seedance Asset Model-to-Video': 'model model_asset_uri prompt resolution duration ratio generate_audio watermark outfit_image outfit_asset_uri extra_reference_asset_uri extra_reference_image reference_video reference_video_asset_uri reference_audio reference_audio_asset_uri'.split(),
    'ComfyUI-Seedance Create Asset Group': 'name description project_name group_type'.split(),
    'ComfyUI-Seedance First-Frame-to-Video': 'model prompt resolution duration ratio generate_audio watermark image image_asset_uri reference_video reference_video_asset_uri reference_audio reference_audio_asset_uri output_format draft'.split(),
    'ComfyUI-Seedance Multimodal-to-Video': 'model prompt resolution duration ratio generate_audio watermark image_1 image_asset_uri_1 image_2 image_asset_uri_2 image_3 image_asset_uri_3 image_4 image_asset_uri_4 image_5 image_asset_uri_5 image_6 image_asset_uri_6 image_7 image_asset_uri_7 image_8 image_asset_uri_8 image_9 image_asset_uri_9 video_1 video_asset_uri_1 audio_1 audio_asset_uri_1 video_2 video_asset_uri_2 audio_2 audio_asset_uri_2 video_3 video_asset_uri_3 audio_3 audio_asset_uri_3'.split(),
    'ComfyUI-Seedance Preview Video': 'video_url'.split(),
    'ComfyUI-Seedance Upload Asset': 'group_id asset_type source_url project_name name wait_for_active image video audio'.split(),
    'ComfyUI-Seedance Voice Clone V3 TTS': 'text custom_speaker_id speech_rate loudness_rate pitch explicit_language tone_fidelity confirm_activation_fee voice_instruction previous_context'.split(),
    'ComfyUI-Seedance Voice Clone V3 Train': 'audio custom_speaker_id language demo_text enable_audio_denoise disable_volume_normalization reference_text'.split(),
    'ComfyUI-Seedream 5.0 Flash': 'prompt size output_format image'.split(),
    'ComfyUI-Seedream 5.0 Lite': 'prompt size output_format sequential_mode max_images web_search image'.split(),
    'ComfyUI-Seedream 5.0 Pro': 'prompt size output_format image'.split(),
    'ComfyUI-Seedream 5.5': 'prompt size output_format image'.split(),
    'ComfyUI-Seedream Save Image': 'images'.split(),
    'Comfyui-Kling-Wrapper Advanced Element Create': 'element_type element_name element_description image image_list video_url element_voice_id extra_payload_json reference_video_input'.split(),
    'Comfyui-Kling-Wrapper Clothing Dupe': 'product_info source_video product_image_1 resolution aspect_ratio voice_id product_image_2 product_image_3 product_image_4 product_image_5 model_image_1 model_image_2 model_image_3 model_image_4 model_image_5 bgm'.split(),
    'Comfyui-Kling-Wrapper Custom Voice Create': 'voice_name audio voice_file voice_url video_id external_task_id callback_url'.split(),
    'Comfyui-Kling-Wrapper Custom Voice List Builder': 'voice_1 voice_2 voice_3 voice_4 extra_voice_ids'.split(),
    'Comfyui-Kling-Wrapper Element List Builder': 'element_1 element_2 element_3 element_4 elements extra_element_ids'.split(),
    'Comfyui-Kling-Wrapper Image2Video': 'model image image_tail prompt negative_prompt cfg_scale mode duration camera_control_type camera_control_config camera_control_value sound voice_preset custom_voice_id custom_voice_list shot_type image_list element_list reference_video'.split(),
    'Comfyui-Kling-Wrapper Kling 4.0 OmniVideo': 'prompt resolution duration aspect_ratio watermark callback_url external_task_id first_frame middle_frames middle_frame last_frame reference_images base_video base_video_url feature_video feature_video_urls element_list custom_voice_list image_1 image_2 image_3 image_4 image_5 image_6 image_7 image_8 image_9 image_10 feature_video_1 feature_video_2 feature_video_3 feature_video_4 feature_video_5'.split(),
    'Comfyui-Kling-Wrapper Kling 4.5 Draft2Video': 'draft_id watermark callback_url external_task_id'.split(),
    'Comfyui-Kling-Wrapper Kling 4.5 Image2Video': 'prompt resolution duration prompt_mode first_frame watermark callback_url external_task_id last_frame'.split(),
    'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video': 'prompt resolution duration prompt_mode aspect_ratio image_1 watermark callback_url external_task_id image_2 image_3 image_4 image_5 image_6 image_7 image_8 image_9'.split(),
    'Comfyui-Kling-Wrapper Kling 4.5 Text2Video': 'prompt resolution duration prompt_mode aspect_ratio watermark callback_url external_task_id'.split(),
    'Comfyui-Kling-Wrapper Kling Video History': 'status days limit cursor task_ids'.split(),
    'Comfyui-Kling-Wrapper Kling Video Task Query': 'query_type identifier wait_until_done'.split(),
    'Comfyui-Kling-Wrapper Lip Sync': 'input face_id video_id video_url video_file video_input video_frames video_info sound_insert_time_ms sound_volume original_audio_volume'.split(),
    'Comfyui-Kling-Wrapper Lip Sync Audio Input': 'audio audio_id audio_file audio_url sound_start_time_ms sound_end_time_ms'.split(),
    'Comfyui-Kling-Wrapper Motion Control': 'model_name reference_image reference_video reference_video_input reference_video_frames reference_video_info prompt negative_prompt mode duration character_orientation keep_original_sound element_list extra_payload_json'.split(),
    'Comfyui-Kling-Wrapper Multi Images To Video': 'model image_list image_tail prompt negative_prompt mode duration aspect_ratio'.split(),
    'Comfyui-Kling-Wrapper Multi Modal Video Edit': 'model prompt reference_video reference_video_input reference_video_frames reference_video_info image_list negative_prompt edit_mode keep_original_sound mode duration aspect_ratio extra_payload_json'.split(),
    'Comfyui-Kling-Wrapper Preview Video': 'video_url'.split(),
    'Comfyui-Kling-Wrapper Text2Video': 'model prompt negative_prompt cfg_scale mode aspect_ratio duration camera_control_type camera_control_config camera_control_value sound voice_preset shot_type image_list element_list reference_video'.split(),
    'ConcatenateVideo': 'videos codec complete_audio'.split(),
    'EmptyImage': 'width height batch_size color'.split(),
    'Get resolution [Crystools]': 'image'.split(),
    'GoumeiAnalysisSheet': 'images'.split(),
    'GoumeiAutoDialogue': 'scenario dialogue_json video_info voice_a voice_b'.split(),
    'GoumeiDialogue': 'scenario dialogue_json video_info timing confirmed voice_a voice_b'.split(),
    'GoumeiMuteVideo': 'video'.split(),
    'GoumeiReferencePack': 'scenario a_front a_back a_face extra_labels b_front b_back b_face extras expected_count selected_details'.split(),
    'GoumeiScenario': 'scenario'.split(),
    'GoumeiSelectLogoDetails': 'analysis_json clothes'.split(),
    'GoumeiVideoPrompt': 'manifest visual_analysis speech_prompt dialogue_report captions_processed scene_notes face_hint'.split(),
    'HappyWan Preview Reference To Video': 'prompt reference_task_type resolution ratio duration audio return_last_frame model'.split(),
    'ImageBatch': 'image1 image2'.split(),
    'ImageBatchMulti': 'inputcount image_1 image_2'.split(),
    'ImageConcatMulti': 'inputcount image_1 direction match_image_size image_2'.split(),
    'ImageCrop': 'image width height x y'.split(),
    'ImageFlip': 'image flip_method'.split(),
    'ImageInvert': 'image'.split(),
    'ImagePass': 'image'.split(),
    'ImageResizeKJv2': 'image width height upscale_method keep_proportion pad_color crop_position divisible_by mask device'.split(),
    'ImageRotate': 'image rotation'.split(),
    'ImageScale': 'image upscale_method width height crop'.split(),
    'JoinImageWithAlpha': 'image alpha'.split(),
    'LASVideoSuperResolution': 'video_url output_resolution local_video output_base_name preserve_audio output_quality_mode'.split(),
    'Load Image Batch': 'mode seed index folder pattern allow_RGBA_output filename_text_extension'.split(),
    'LoadAudio': 'audio'.split(),
    'LoadImage': 'image'.split(),
    'LoadVideo': 'file'.split(),
    'MagicAudioSpeed': 'audio speed method'.split(),
    'MagicPromptSelect': 'prompt_name'.split(),
    'MediaInput.Batch': 'image1 image2'.split(),
    'MediaInput.Bind': 'media prompt stage append_labels seed_group'.split(),
    'MediaInput.Collect': 'stage images videos audios'.split(),
    'MediaInput.Error': 'reason'.split(),
    'MediaInput.Files': 'manifest'.split(),
    'MediaInput.Merge': 'a b'.split(),
    'MediaInput.PickAudio': 'media index'.split(),
    'MediaInput.PickImage': 'media index'.split(),
    'MediaInput.PickVideo': 'media index'.split(),
    'MediaInput.Tensor': 'image target model task'.split(),
    'MediaInput.Text': 'prompt notes'.split(),
    'MiniMax H3 Content Builder': 'prompt first_frame last_frame image_1 image_2 image_3 image_4 image_5 image_6 image_7 image_8 image_9 video_1 video_2 video_3 audio_1 audio_2 audio_3'.split(),
    'MiniMax H3 Context IR': 'content duration ratio'.split(),
    'MiniMax H3 Fast Generate Video': 'content resolution duration ratio'.split(),
    'MiniMax H3 Generate Video': 'content resolution duration ratio'.split(),
    'MiniMax H3 Max Generate Video': 'content resolution duration ratio prompt_expansion_mode seed'.split(),
    'MiniMax H3 Max Turbo Generate Video': 'content resolution duration ratio prompt_expansion_mode seed'.split(),
    'MiniMax H3 Preview Video': 'video_url'.split(),
    'MiniMaxTextToSpeech': 'voice_id text model speed volume pitch'.split(),
    'MiniMaxVoiceClone': 'reference_audio voice_id need_noise_reduction need_volume_normalization'.split(),
    'PreviewAny': 'source'.split(),
    'PreviewAudio': 'audio'.split(),
    'PreviewImage': 'images'.split(),
    'PrimitiveStringMultiline': 'value'.split(),
    'QwenImageAPI': 'model prompt protocol size n seed prompt_extend prompt_extend_mode enable_thinking watermark negative_prompt response_format image_urls reference_images base_url api_key timeout'.split(),
    'ResolutionSelector': 'aspect_ratio megapixels multiple preview'.split(),
    'SaveAudio': 'audio filename_prefix'.split(),
    'SaveAudioMP3': 'audio filename_prefix quality'.split(),
    'SaveImage': 'images filename_prefix'.split(),
    'SaveVideo': 'video filename_prefix format codec format.codec format.codec.encoding codec.encoding'.split(),
    'Show any [Crystools]': 'any_value console display prefix'.split(),
    'SimpleCalculatorKJ': 'expression variables'.split(),
    'StringConcatenate': 'string_a string_b delimiter'.split(),
    'StringConstantMultiline': 'string strip_newlines'.split(),
    'TencentMPSVideoEnhance': 'video_url scene output_resolution local_video output_base_name resume_task_id'.split(),
    'TencentSubtitleBurn': 'local_video subtitle_format subtitle_position font_name font_size font_color font_alpha background_alpha accurate_mode need_wordlist adapt_words target_language subtitle_language_mode auto_wrap max_chars_per_line margin_v strip_punctuation max_chars_per_cue video_file video_url vhs_video_info'.split(),
    'Text Concatenate': 'delimiter clean_whitespace text_a text_b text_c text_d text_e text_f text_g text_h text_i text_j text_k text_l text_m text_n text_o text_p text_q text_r text_s text_t text_u text_v text_w text_x'.split(),
    'Text Multiline': 'text dynamic_prompts'.split(),
    'TrimAudioDuration': 'audio start_index duration'.split(),
    'VHS_LoadVideo': 'video force_rate custom_width custom_height frame_load_cap skip_first_frames select_every_nth meta_batch vae format'.split(),
    'VHS_VideoCombine': 'images frame_rate loop_count filename_prefix format pingpong save_output audio meta_batch vae pix_fmt crf save_metadata trim_to_audio dither lossless quality'.split(),
    'VHS_VideoInfo': 'video_info'.split(),
    'VHS_VideoInfoLoaded': 'video_info'.split(),
    'VHS_VideoInfoSource': 'video_info'.split(),
    'Video Preprocess Detect Captions': 'video vl_model pad samples'.split(),
    'Video Preprocess Mask Faces': 'video scope pad min_confidence max_gap cross_check on_failure face_image_label fill'.split(),
    'Video Preprocess Mask Faces (IMM)': 'video confidence min_size scale_ratio blur_radius crf on_failure face_image_label license_plate imm_project timeout'.split(),
    'Video Preprocess Preview': 'video'.split(),
    'Video Preprocess Process Captions': 'video method caption_boxes ims_fallback ims_region ims_model_id ims_times ims_timeout'.split(),
    'Video Preprocess Remove Audio': 'video'.split(),
    'Video Preprocess Validate': 'video'.split(),
    'Video Slice': 'video start_time duration strict_duration'.split(),
    'VolcengineVideoEnhance': 'video_url output_resolution local_video output_base_name preserve_audio output_quality_mode tool_version scene bitrate_level fps bit_depth'.split(),
    'Wan 3.0 API Preview Video': 'video_url'.split(),
    'Wan 3.0 API Reference To Video': 'model_version prompt resolution aspect_ratio duration negative_prompt enhance_prompt seed super_resolution audio_generation reference_images reference_video_1 reference_video_2 reference_video_3 reference_video_4 reference_video_5 reference_audio_1 reference_audio_2 reference_audio_3 reference_audio_4 reference_audio_5 reference_file_url reference_link_url'.split(),
    'Wan27ImageAPI': 'model prompt call_mode size enable_sequential n seed thinking_mode watermark bbox_list color_palette resume_task_id image_urls reference_images base_url api_key timeout'.split(),
    'easy mathInt': 'a b operation'.split(),
    'easy showAnything': 'anything'.split(),
}

LINK_ONLY = {
    'Audio Cut (mtb)': 'audio'.split(),
    'BatchImagesNode': 'images'.split(),
    'ComfyUI-GPT-image Edit': 'images'.split(),
    'ComfyUI-LLM Agent SDK': 'reference_images images mask'.split(),
    'ComfyUI-LLM Agent Task': 'reference_images images mask'.split(),
    'ComfyUI-LLM Bailian ASR': 'video'.split(),
    'ComfyUI-LLM Claude': 'image'.split(),
    'ComfyUI-LLM GPT': 'image'.split(),
    'ComfyUI-LLM Gemini': 'image video'.split(),
    'ComfyUI-LLM Gemini 4 Agent': 'reference_images images mask videos original_mp4s audios'.split(),
    'ComfyUI-LLM Qwen': 'image'.split(),
    'ComfyUI-LLM Qwen Agent': 'reference_images images mask video audio'.split(),
    'ComfyUI-LLM Qwen Bailian': 'image video'.split(),
    'ComfyUI-LLM Video Info': 'video'.split(),
    'ComfyUI-LLM Video Output': 'video'.split(),
    'ComfyUI-Nanobanana Nano Banana 2': 'images'.split(),
    'ComfyUI-Nanobanana Nano Banana 2.1': 'images'.split(),
    'ComfyUI-Nanobanana Nano Banana 3 Advanced': 'images mask conversation references'.split(),
    'ComfyUI-Nanobanana Nano Banana 3 Save Image': 'images'.split(),
    'ComfyUI-Nanobanana Nano Banana Pro': 'images'.split(),
    'ComfyUI-Nanobanana Save Image': 'images'.split(),
    'ComfyUI-Seedance Asset Model-to-Video': 'outfit_image extra_reference_image reference_video reference_audio'.split(),
    'ComfyUI-Seedance First-Frame-to-Video': 'image reference_video reference_audio'.split(),
    'ComfyUI-Seedance Multimodal-to-Video': 'image_1 image_2 image_3 image_4 image_5 image_6 image_7 image_8 image_9 video_1 audio_1 video_2 audio_2 video_3 audio_3'.split(),
    'ComfyUI-Seedance Upload Asset': 'image video audio'.split(),
    'ComfyUI-Seedance Voice Clone V3 Train': 'audio'.split(),
    'ComfyUI-Seedream 5.0 Flash': 'image'.split(),
    'ComfyUI-Seedream 5.0 Lite': 'image'.split(),
    'ComfyUI-Seedream 5.0 Pro': 'image'.split(),
    'ComfyUI-Seedream 5.5': 'image'.split(),
    'ComfyUI-Seedream Save Image': 'images'.split(),
    'Comfyui-Kling-Wrapper Advanced Element Create': 'image image_list reference_video_input'.split(),
    'Comfyui-Kling-Wrapper Clothing Dupe': 'source_video product_image_1 product_image_2 product_image_3 product_image_4 product_image_5 model_image_1 model_image_2 model_image_3 model_image_4 model_image_5 bgm'.split(),
    'Comfyui-Kling-Wrapper Custom Voice Create': 'audio'.split(),
    'Comfyui-Kling-Wrapper Element List Builder': 'element_1 element_2 element_3 element_4 elements'.split(),
    'Comfyui-Kling-Wrapper Image2Video': 'image image_tail custom_voice_list image_list element_list'.split(),
    'Comfyui-Kling-Wrapper Kling 4.0 OmniVideo': 'first_frame middle_frames middle_frame last_frame reference_images base_video feature_video element_list custom_voice_list image_1 image_2 image_3 image_4 image_5 image_6 image_7 image_8 image_9 image_10 feature_video_1 feature_video_2 feature_video_3 feature_video_4 feature_video_5'.split(),
    'Comfyui-Kling-Wrapper Kling 4.5 Image2Video': 'first_frame last_frame'.split(),
    'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video': 'image_1 image_2 image_3 image_4 image_5 image_6 image_7 image_8 image_9'.split(),
    'Comfyui-Kling-Wrapper Lip Sync': 'input video_input video_frames video_info'.split(),
    'Comfyui-Kling-Wrapper Lip Sync Audio Input': 'audio'.split(),
    'Comfyui-Kling-Wrapper Motion Control': 'reference_image reference_video_input reference_video_frames reference_video_info element_list'.split(),
    'Comfyui-Kling-Wrapper Multi Images To Video': 'image_list image_tail'.split(),
    'Comfyui-Kling-Wrapper Multi Modal Video Edit': 'reference_video_input reference_video_frames reference_video_info image_list'.split(),
    'Comfyui-Kling-Wrapper Text2Video': 'image_list element_list'.split(),
    'ConcatenateVideo': 'videos complete_audio'.split(),
    'Get resolution [Crystools]': 'image'.split(),
    'GoumeiAnalysisSheet': 'images'.split(),
    'GoumeiAutoDialogue': 'voice_a voice_b'.split(),
    'GoumeiDialogue': 'voice_a voice_b'.split(),
    'GoumeiMuteVideo': 'video'.split(),
    'GoumeiReferencePack': 'a_front a_back a_face b_front b_back b_face extras selected_details'.split(),
    'GoumeiSelectLogoDetails': 'clothes'.split(),
    'ImageBatch': 'image1 image2'.split(),
    'ImageBatchMulti': 'image_1 image_2'.split(),
    'ImageConcatMulti': 'image_1 image_2'.split(),
    'ImageCrop': 'image'.split(),
    'ImageFlip': 'image'.split(),
    'ImageInvert': 'image'.split(),
    'ImagePass': 'image'.split(),
    'ImageResizeKJv2': 'image mask'.split(),
    'ImageRotate': 'image'.split(),
    'ImageScale': 'image'.split(),
    'JoinImageWithAlpha': 'image alpha'.split(),
    'MagicAudioSpeed': 'audio'.split(),
    'MediaInput.Batch': 'image1 image2'.split(),
    'MediaInput.Bind': 'media'.split(),
    'MediaInput.Collect': 'images videos audios'.split(),
    'MediaInput.Merge': 'a b'.split(),
    'MediaInput.PickAudio': 'media'.split(),
    'MediaInput.PickImage': 'media'.split(),
    'MediaInput.PickVideo': 'media'.split(),
    'MediaInput.Tensor': 'image'.split(),
    'MiniMax H3 Content Builder': 'first_frame last_frame image_1 image_2 image_3 image_4 image_5 image_6 image_7 image_8 image_9 video_1 video_2 video_3 audio_1 audio_2 audio_3'.split(),
    'MiniMax H3 Context IR': 'content'.split(),
    'MiniMax H3 Fast Generate Video': 'content'.split(),
    'MiniMax H3 Generate Video': 'content'.split(),
    'MiniMax H3 Max Generate Video': 'content'.split(),
    'MiniMax H3 Max Turbo Generate Video': 'content'.split(),
    'MiniMaxVoiceClone': 'reference_audio'.split(),
    'PreviewAudio': 'audio'.split(),
    'PreviewImage': 'images'.split(),
    'QwenImageAPI': 'reference_images'.split(),
    'SaveAudio': 'audio'.split(),
    'SaveAudioMP3': 'audio'.split(),
    'SaveImage': 'images'.split(),
    'SaveVideo': 'video'.split(),
    'SimpleCalculatorKJ': 'variables'.split(),
    'TencentSubtitleBurn': 'vhs_video_info'.split(),
    'TrimAudioDuration': 'audio'.split(),
    'VHS_LoadVideo': 'meta_batch vae'.split(),
    'VHS_VideoCombine': 'images audio meta_batch vae'.split(),
    'VHS_VideoInfo': 'video_info'.split(),
    'VHS_VideoInfoLoaded': 'video_info'.split(),
    'VHS_VideoInfoSource': 'video_info'.split(),
    'Video Preprocess Detect Captions': 'video'.split(),
    'Video Preprocess Mask Faces': 'video'.split(),
    'Video Preprocess Mask Faces (IMM)': 'video'.split(),
    'Video Preprocess Preview': 'video'.split(),
    'Video Preprocess Process Captions': 'video'.split(),
    'Video Preprocess Remove Audio': 'video'.split(),
    'Video Preprocess Validate': 'video'.split(),
    'Video Slice': 'video'.split(),
    'Wan 3.0 API Reference To Video': 'reference_images reference_video_1 reference_video_2 reference_video_3 reference_video_4 reference_video_5 reference_audio_1 reference_audio_2 reference_audio_3 reference_audio_4 reference_audio_5'.split(),
    'Wan27ImageAPI': 'reference_images'.split(),
}


ID = re.compile(r'[a-zA-Z0-9_-]{1,64}(?::[a-zA-Z0-9_-]{1,64}){0,12}')
UNSAFE = re.compile(r'(?:[a-z][a-z0-9+.-]*://|(?:^|\s)(?:file:|data:|/[^ /]|\\\\)|[a-z]:[\\/]|(?:^|[/\\])\.\.([/\\]|$)|'
                    r'-----BEGIN [A-Z ]*PRIVATE KEY|\bBearer\s+\S+|\bsk-[a-z0-9_-]{16,}|\x00|[\ud800-\udfff])', re.I)
PRIVATE = re.compile(r'api_?key|authorization|password|secret|credential|cookie|token$|base_url|callback_url|'
                     r'input_path|output_dir|extra_payload_json|skill_override|model_override')
LOAD = {'LoadAudio':('audio','wav'), 'LoadImage':('image','png'), 'LoadVideo':('file','mp4'), 'VHS_LoadVideo':('video','mp4')}
MEDIA = {'image':'png','video':'mp4','audio':'wav'}
DYNAMIC = {'images':'image', 'videos':'video', 'audios':'audio', 'reference_images':'image', 'extras':'image',
           'clothes':'image', 'middle_frame':'middle_frame_', 'references':'reference_', 'elements':'element_',
           'original_mp4s':'original_mp4_'}
BOUNDS = {'width':(0,4096),'height':(0,4096),'custom_width':(0,2048),'custom_height':(0,2048),
          'batch_size':(1,8),'inputcount':(1,32),'frame_load_cap':(0,480),'loop_count':(0,8),
          'parallel_requests':(1,4),'max_agent_turns':(1,16),'max_images':(1,16),'layer_count':(1,32),
          'n':(1,16),'crf':(0,51),'x':(0,16384),'y':(0,16384)}


def require(ok):
    if not ok:
        raise ValueError('Invalid business workflow')


def safe_text(value):
    require(isinstance(value,str) and len(value)<=65536 and not UNSAFE.search(value))


def relative(value):
    require(isinstance(value,str) and len(value)<=300 and re.fullmatch(r'[\w()（） .,-]+(?:/[\w()（） .,-]+){0,5}',value))
    require(all(part==part.strip(' .') for part in value.split('/')))


def upload(value,ext):
    relative(value)
    require(re.fullmatch(r'[a-f0-9]{32}\.'+ext,value.rsplit('/',1)[-1]))


def manifest(raw):
    safe_text(raw)
    try:
        data=json.loads(raw)
    except RecursionError:
        raise ValueError('Invalid manifest') from None
    require(isinstance(data,dict) and data.get('version')==1 and isinstance(data.get('items'),list) and len(data['items'])<=100)
    items=[]
    for row in data['items']:
        require(isinstance(row,dict) and isinstance(row.get('file'),str))
        if not row['file']:
            continue
        require(isinstance(row.get('kind'),str) and row['kind'] in MEDIA and '/' not in row['file'])
        upload(row['file'],MEDIA[row['kind']])
        item={key:row[key] for key in ('kind','file','label','role','stage') if key in row}
        for value in item.values():
            safe_text(value)
        items.append(item)
    opts=data.get('settings',{})
    require(isinstance(opts,dict))
    settings={}
    for key, maximum in {'max_edge':4096,'max_pixels':16777216,'max_mb':256,'quality':100,'video_edge':4096,'audio_rate':192000}.items():
        if key in opts:
            require(type(opts[key]) is int and 0<=opts[key]<=maximum)
            settings[key]=opts[key]
    for key in ('mode','format','target','cache','pad','mp4'):
        if key in opts:
            if key in ('cache','pad','mp4'):
                require(type(opts[key]) is bool)
            else:
                safe_text(opts[key])
            settings[key]=opts[key]
    return json.dumps(dict(version=1,items=items,settings=settings),ensure_ascii=False)


def dynamic(name,key):
    if name in ('ImageBatchMulti','ImageConcatMulti') and re.fullmatch(r'image_([1-9]|[12][0-9]|3[0-2])',key):
        return True
    base,_,suffix=key.partition('.')
    if base not in LINK_ONLY.get(name,()):
        return False
    if base=='variables':
        return bool(re.fullmatch('[a-k]',suffix))
    return base in DYNAMIC and bool(re.fullmatch(DYNAMIC[base]+r'(?:[0-9]{1,2}|100)',suffix))


def clean_fields(name,fields,graph,parents):
    require(isinstance(fields,dict) and len(fields)<=128)
    result={}
    for key,value in fields.items():
        require(isinstance(key,str) and (key in FIELDS[name] or dynamic(name,key)))
        if PRIVATE.search(key):
            require(value in ('',None,'{}'))
            continue
        if value is None or (key=='preview' and name=='ResolutionSelector'):
            continue
        link=isinstance(value,list)
        if link:
            require(len(value)==2 and isinstance(value[0],str) and value[0] in graph and type(value[1]) is int and 0<=value[1]<=127)
            parents.add(value[0])
            value=list(value)
        else:
            require(key not in LINK_ONLY.get(name,()) and not dynamic(name,key))
            if isinstance(value,str):
                safe_text(value)
            else:
                require(type(value) in (bool,int,float) and -(1<<63)<=value<(1<<64) and math.isfinite(value))
        if key in BOUNDS:
            lo,hi=BOUNDS[key]
            require(type(value) is int and lo<=value<=hi)
        if key in ('frame_rate','force_rate','megapixels'):
            require(type(value) in (float,int) and 0<=value<=(16 if key=='megapixels' else 120))
        if key=='filename_prefix' or key=='output_base_name':
            relative(value)
            require(len(value)<=200)
        if key=='folder':
            require(isinstance(value,str))
            relative(value.removesuffix(' [input]'))
        if key=='pattern':
            require(isinstance(value,str) and re.fullmatch(r'[\w*?. -]{1,80}',value) and '**' not in value)
        if key=='filename_text_extension':
            require(type(value) is bool)
        if key=='protocol':
            require(value in ('openai','dashscope'))
        if key=='reference_video' and name.startswith('Comfyui-Kling-Wrapper '):
            require(value=='' or link and graph[value[0]].get('class_type') in GATEWAY)
        if key=='expression':
            require(isinstance(value,str) and re.fullmatch(r'[a-k0-9 ()+*./%-]{1,128}',value) and '**' not in value)
        if key in ('audio_file','voice_file','video_file','local_video') or (name in ('ComfyUI-LLM Concat Video Files','ComfyUI-LLM Timestamp Concat') and key in ('video_1','video_2')):
            require(value=='')
        if re.search(r'_(?:urls?|uri)(?:_\d+)?$',key) and value!='':
            require(link and name in GATEWAY and graph[value[0]].get('class_type') in GATEWAY)
        if key=='skill' or key=='prompt_name':
            require(isinstance(value,str) and not re.search(r'[/\\:]|\.\.',value))
        if key=='manifest' and name=='MediaInput.Files':
            value=manifest(value)
        if key=='console':
            value=False
        result[key]=value
    if name in LOAD:
        key,ext=LOAD[name]
        upload(result.get(key),ext)
    if name=='ImageResizeKJv2':
        require(result.get('device','cpu')=='cpu')
    if name=='VHS_VideoCombine':
        require(result.get('format') in ('video/h264-mp4','image/gif','image/webp'))
        require(result.get('pix_fmt','yuv420p') in ('yuv420p','yuv420p10le'))
        require('vae' not in result and 'meta_batch' not in result)
    if name=='VHS_LoadVideo':
        w,h=result.get('custom_width') or 1920,result.get('custom_height') or 1080
        maximum=max(1,min(480,36000000//(w*h)))
        result['frame_load_cap']=min(result.get('frame_load_cap') or maximum,maximum)
    return result


def clean_prompt(body, *, preflight=False, enabled=frozenset()):
    require(isinstance(body,dict))
    graph=body.get('prompt')
    require(isinstance(graph,dict) and 1<=len(graph)<=256)
    result={'prompt':{}}
    if 'client_id' in body:
        client=body['client_id']
        require(isinstance(client,str) and re.fullmatch('[a-zA-Z0-9_-]{1,128}',client))
        result['client_id']=client
    for key,node in graph.items():
        require(isinstance(key,str) and len(key)<=160 and ID.fullmatch(key) and isinstance(node,dict))
        name=node.get('class_type')
        require(isinstance(name,str) and name in CPU|GATEWAY and name in FIELDS)
        if name in GATEWAY and not preflight and name not in enabled:
            raise GatewayRequired('Provider gateway required')
    parents={}
    pixels=0
    for key,node in graph.items():
        name=node['class_type']
        parents[key]=set()
        fields=clean_fields(name,node.get('inputs'),graph,parents[key])
        if name in ('EmptyImage','ImageScale','ImageCrop','ImageResizeKJv2'):
            w,h=fields.get('width'),fields.get('height')
            require(w is not None and h is not None and (w and h or name in ('ImageScale','ImageResizeKJv2') and (w or h)))
            area=(w or h)*(h or w)*fields.get('batch_size',1)
            require(area<=16777216)
            pixels+=area
        result['prompt'][key]=dict(class_type=name,inputs=fields)
    require(pixels<=33554432 and len(json.dumps(result,ensure_ascii=False).encode())<=2<<20)
    while parents:
        ready={k for k,deps in parents.items() if not deps}
        require(ready)
        parents={k:deps-ready for k,deps in parents.items() if k not in ready}
    return result
